"""
NIFTY 200 stock screener - backend (v2).

Run:  python app.py   ->  open http://127.0.0.1:5001
Data: Yahoo Finance via the `yfinance` package (NSE tickers, suffix ".NS").

New in v2
  * Dividend yield, PEG, P/B, EV/EBITDA, promoter (insider) holding
  * 52-week high/low distance, RSI(14), 50/200-day moving-average signals
  * Query box: "ROE > 15 AND DE < 0.5 AND (PE < 25 OR PEG < 1)"  (no eval, own parser)
"""
import json
import logging
import math
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
import requests
import yfinance as yf
from flask import Flask, jsonify, request, send_from_directory

# ----------------------------------------------------------------------------
# Config
# ----------------------------------------------------------------------------
BASE = Path(__file__).parent
CACHE_DIR = BASE / "cache"
CACHE_FILE = CACHE_DIR / "screener_data.json"
CACHE_VERSION = 2         # bump when the record shape changes -> old caches are ignored
UNIVERSE_FILE = BASE / "nifty200.csv"
NIFTY200_URL = "https://nsearchives.nseindia.com/content/indices/ind_nifty200list.csv"

CACHE_TTL_HOURS = 12
WORKERS = 4               # keep low; Yahoo rate-limits aggressive scrapers
CRORE = 1e7

# Market-cap buckets in INR crore (edit to match the latest AMFI list)
LARGE_CAP_MIN_CR = 100_000
MID_CAP_MIN_CR = 30_000

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("screener")

app = Flask(__name__, static_folder=None)

state = {
    "records": [],
    "updated_at": None,
    "refreshing": False,
    "done": 0,
    "total": 0,
    "error": None,
}
lock = threading.Lock()

# Watchlist: ordered list of NSE symbols, kept in cache/watchlist.json
WATCHLIST_FILE = CACHE_DIR / "watchlist.json"
SYMBOL_RE = re.compile(r"^[A-Z0-9&\-]{1,20}$")   # covers symbols like M&M and BAJAJ-AUTO
watch_lock = threading.Lock()


def load_watchlist():
    try:
        return [s for s in json.loads(WATCHLIST_FILE.read_text()) if isinstance(s, str)]
    except Exception:
        return []


def save_watchlist(symbols):
    CACHE_DIR.mkdir(exist_ok=True)
    WATCHLIST_FILE.write_text(json.dumps(symbols))


watchlist = load_watchlist()


# ----------------------------------------------------------------------------
# Universe (NIFTY 200 constituents)
# ----------------------------------------------------------------------------
def load_universe() -> pd.DataFrame:
    """Download the NIFTY 200 list from NSE; fall back to a local nifty200.csv."""
    fresh_enough = (
        UNIVERSE_FILE.exists()
        and (time.time() - UNIVERSE_FILE.stat().st_mtime) < 30 * 24 * 3600
    )
    if not fresh_enough:
        try:
            r = requests.get(
                NIFTY200_URL,
                headers={"User-Agent": "Mozilla/5.0", "Accept": "text/csv,*/*"},
                timeout=20,
            )
            r.raise_for_status()
            UNIVERSE_FILE.write_bytes(r.content)
            log.info("Downloaded NIFTY 200 list from NSE")
        except Exception as e:
            log.warning("Could not download NIFTY 200 list: %s", e)

    if not UNIVERSE_FILE.exists():
        raise RuntimeError(
            "NIFTY 200 list not found. Download it from NSE "
            "(niftyindices.com -> Indices -> NIFTY 200 -> constituents CSV) "
            "and save it as nifty200.csv next to app.py."
        )

    df = pd.read_csv(UNIVERSE_FILE)
    df.columns = [c.strip() for c in df.columns]
    df = df.rename(columns={"Company Name": "name", "Industry": "sector", "Symbol": "symbol"})
    return df[["symbol", "name", "sector"]].dropna(subset=["symbol"]).reset_index(drop=True)


# ----------------------------------------------------------------------------
# Metric helpers
# ----------------------------------------------------------------------------
def clean(x, nd=2):
    """Round and convert NaN/inf/None to None so the JSON stays valid."""
    try:
        if x is None:
            return None
        x = float(x)
        if math.isnan(x) or math.isinf(x):
            return None
        return round(x, nd)
    except (TypeError, ValueError):
        return None


def series_of(df, *names):
    """First matching row of a yfinance statement as a newest-first float Series."""
    if df is None or getattr(df, "empty", True):
        return None
    for n in names:
        if n in df.index:
            s = df.loc[n].dropna()
            if len(s):
                return s.sort_index(ascending=False).astype(float)
    return None


def cagr(s, years=3):
    """CAGR in %. Yahoo only exposes ~4 annual columns, so 3Y is the practical maximum."""
    if s is None or len(s) < years + 1:
        return None
    new, old = s.iloc[0], s.iloc[years]
    if new <= 0 or old <= 0:
        return None
    return ((new / old) ** (1 / years) - 1) * 100


def cap_bucket(mcap_cr):
    if mcap_cr is None:
        return None
    if mcap_cr >= LARGE_CAP_MIN_CR:
        return "Large"
    if mcap_cr >= MID_CAP_MIN_CR:
        return "Mid"
    return "Small"


def rsi_wilder(close: pd.Series, n: int = 14):
    """RSI(14) with Wilder smoothing; returns the latest value."""
    delta = close.diff()
    gain = delta.clip(lower=0).ewm(alpha=1 / n, adjust=False, min_periods=n).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1 / n, adjust=False, min_periods=n).mean()
    if len(close) <= n or pd.isna(gain.iloc[-1]) or pd.isna(loss.iloc[-1]):
        return None
    if loss.iloc[-1] == 0:
        return 100.0
    rs = gain.iloc[-1] / loss.iloc[-1]
    return 100 - 100 / (1 + rs)


def technicals(hist):
    """52-week range distance, RSI and moving-average signals from ~1 year of daily bars."""
    out = {
        "last_close": None, "dist_52w_high": None, "dist_52w_low": None, "rsi": None,
        "dma50_gap": None, "dma200_gap": None,
        "above_dma50": None, "above_dma200": None, "golden_cross": None,
    }
    if hist is None or getattr(hist, "empty", True) or "Close" not in hist:
        return out
    close = hist["Close"].dropna()
    if len(close) < 30:
        return out

    last = float(close.iloc[-1])
    out["last_close"] = last
    high = float(hist["High"].dropna().max())
    low = float(hist["Low"].dropna().min())
    out["dist_52w_high"] = (last / high - 1) * 100 if high else None   # 0 = at high, -20 = 20% below
    out["dist_52w_low"] = (last / low - 1) * 100 if low else None
    out["rsi"] = rsi_wilder(close)

    d50 = d200 = None
    if len(close) >= 50:
        d50 = float(close.tail(50).mean())
        out["dma50_gap"] = (last / d50 - 1) * 100
        out["above_dma50"] = bool(last > d50)
    if len(close) >= 200:
        d200 = float(close.tail(200).mean())
        out["dma200_gap"] = (last / d200 - 1) * 100
        out["above_dma200"] = bool(last > d200)
    if d50 is not None and d200 is not None:
        out["golden_cross"] = bool(d50 > d200)
    return out


def fetch_stock(row):
    sym = row["symbol"]
    last_err = None
    for attempt in range(3):
        try:
            t = yf.Ticker(f"{sym}.NS")
            info = t.info or {}
            if not info.get("marketCap") and attempt < 2:
                raise RuntimeError("empty info")

            fin, bs, cf = t.financials, t.balance_sheet, t.cashflow
            tech = technicals(t.history(period="1y", auto_adjust=False))

            price = info.get("currentPrice") or info.get("regularMarketPrice") or tech["last_close"]
            mcap_cr = clean(info["marketCap"] / CRORE, 0) if info.get("marketCap") else None

            revenue = series_of(fin, "Total Revenue", "Operating Revenue")
            net_income = series_of(fin, "Net Income", "Net Income Common Stockholders")
            op_income = series_of(fin, "Operating Income")
            ebit = series_of(fin, "EBIT", "Operating Income")

            # OPM
            opm = None
            if op_income is not None and revenue is not None and revenue.iloc[0]:
                opm = op_income.iloc[0] / revenue.iloc[0] * 100
            elif info.get("operatingMargins") is not None:
                opm = info["operatingMargins"] * 100

            # ROCE = EBIT / (Total assets - Current liabilities)
            roce = None
            total_assets = series_of(bs, "Total Assets")
            cur_liab = series_of(bs, "Current Liabilities", "Total Current Liabilities")
            if ebit is not None and total_assets is not None and cur_liab is not None:
                cap_employed = total_assets.iloc[0] - cur_liab.iloc[0]
                if cap_employed > 0:
                    roce = ebit.iloc[0] / cap_employed * 100

            # ROE
            roe = info["returnOnEquity"] * 100 if info.get("returnOnEquity") is not None else None

            # Debt / Equity (Yahoo reports it in %, e.g. 45 = 0.45)
            de = info["debtToEquity"] / 100 if info.get("debtToEquity") is not None else None
            if de is None:
                debt = series_of(bs, "Total Debt")
                equity = series_of(bs, "Stockholders Equity", "Common Stock Equity")
                if debt is not None and equity is not None and equity.iloc[0] > 0:
                    de = debt.iloc[0] / equity.iloc[0]

            # Free cash flow
            fcf_series = series_of(cf, "Free Cash Flow")
            fcf = fcf_series.iloc[0] if fcf_series is not None else info.get("freeCashflow")
            fcf_improving = (
                bool(fcf_series.iloc[0] > fcf_series.iloc[1])
                if fcf_series is not None and len(fcf_series) >= 2
                else None
            )

            # Dividend yield from the annual rate (avoids the percent-vs-fraction ambiguity
            # in Yahoo's own dividendYield field). No rate on a listed company = 0.
            div_rate = info.get("dividendRate") or info.get("trailingAnnualDividendRate")
            if div_rate and price:
                div_yield = div_rate / price * 100
            else:
                div_yield = 0.0 if info.get("marketCap") else None

            # Yahoo's "held by insiders" is the closest free proxy for promoter holding.
            promoter = (
                info["heldPercentInsiders"] * 100
                if info.get("heldPercentInsiders") is not None else None
            )

            return {
                "symbol": sym,
                "name": row["name"],
                "sector": row["sector"],
                "price": clean(price),
                "mcap_cr": mcap_cr,
                "cap": cap_bucket(mcap_cr),
                "pe": clean(info.get("trailingPE")),
                "peg": clean(info.get("trailingPegRatio") or info.get("pegRatio")),
                "pb": clean(info.get("priceToBook")),
                "ev_ebitda": clean(info.get("enterpriseToEbitda")),
                "roe": clean(roe),
                "roce": clean(roce),
                "de": clean(de),
                "sales_cagr_3y": clean(cagr(revenue)),
                "profit_cagr_3y": clean(cagr(net_income)),
                "opm": clean(opm),
                "fcf_cr": clean(fcf / CRORE, 0) if fcf is not None else None,
                "fcf_improving": fcf_improving,
                "div_yield": clean(div_yield),
                "promoter": clean(promoter),
                "dist_52w_high": clean(tech["dist_52w_high"]),
                "dist_52w_low": clean(tech["dist_52w_low"]),
                "rsi": clean(tech["rsi"], 1),
                "dma50_gap": clean(tech["dma50_gap"]),
                "dma200_gap": clean(tech["dma200_gap"]),
                "above_dma50": tech["above_dma50"],
                "above_dma200": tech["above_dma200"],
                "golden_cross": tech["golden_cross"],
            }
        except Exception as e:  # network hiccup / rate limit -> back off and retry
            last_err = e
            time.sleep(1.5 * (attempt + 1))
    log.warning("Giving up on %s: %s", sym, last_err)
    return None


# ----------------------------------------------------------------------------
# Refresh + cache
# ----------------------------------------------------------------------------
def save_cache():
    CACHE_DIR.mkdir(exist_ok=True)
    CACHE_FILE.write_text(json.dumps({
        "version": CACHE_VERSION,
        "updated_at": state["updated_at"],
        "records": state["records"],
    }))


def load_cache():
    if not CACHE_FILE.exists():
        return False
    try:
        data = json.loads(CACHE_FILE.read_text())
        if data.get("version") != CACHE_VERSION:
            log.info("Cache is from an older version; ignoring it")
            return False
        state["records"] = data["records"]
        state["updated_at"] = data["updated_at"]
        return True
    except Exception as e:
        log.warning("Bad cache file: %s", e)
        return False


def cache_is_stale():
    if not state["updated_at"]:
        return True
    age = datetime.now(timezone.utc) - datetime.fromisoformat(state["updated_at"])
    return age.total_seconds() > CACHE_TTL_HOURS * 3600


def refresh_worker():
    try:
        universe = load_universe()
        rows = universe.to_dict("records")
        with lock:
            state.update(refreshing=True, done=0, total=len(rows), error=None)

        fresh = []
        # With no cache yet, show partial results as they arrive.
        if not state["records"]:
            state["records"] = fresh

        with ThreadPoolExecutor(max_workers=WORKERS) as pool:
            futures = [pool.submit(fetch_stock, r) for r in rows]
            for fut in as_completed(futures):
                rec = fut.result()
                with lock:
                    state["done"] += 1
                    if rec:
                        fresh.append(rec)

        if len(fresh) < len(rows) // 2:
            raise RuntimeError(f"Yahoo returned only {len(fresh)} of {len(rows)} stocks. Try again later.")

        with lock:
            state["records"] = fresh
            state["updated_at"] = datetime.now(timezone.utc).isoformat()
        save_cache()
        log.info("Refresh complete: %d/%d stocks", len(fresh), len(rows))
    except Exception as e:
        log.exception("Refresh failed")
        state["error"] = str(e)
    finally:
        state["refreshing"] = False


def start_refresh():
    with lock:
        if state["refreshing"]:
            return False
        state["refreshing"] = True
    threading.Thread(target=refresh_worker, daemon=True).start()
    return True


# ----------------------------------------------------------------------------
# Query language:  ROE > 15 AND DE < 0.5 AND (PE < 25 OR PEG < 1)
#
#   comparisons : >  >=  <  <=  =  ==  !=      (field vs number, string or another field)
#   combine     : AND  OR  NOT  ( )
#   lists       : CAP IN ('Large', 'Mid')
#   booleans    : GOLDEN_CROSS, ABOVE_DMA200 can stand alone or be compared to TRUE/FALSE
#   missing data: a comparison on a missing value is "unknown" and never matches
# ----------------------------------------------------------------------------
class QueryError(ValueError):
    pass


# (name, record key, description, extra aliases)
FIELDS = [
    ("MCAP", "mcap_cr", "Market cap in Rs crore", ["MARKET_CAP"]),
    ("PRICE", "price", "Last price in Rs", []),
    ("PE", "pe", "Trailing P/E", []),
    ("PEG", "peg", "PEG ratio", []),
    ("PB", "pb", "Price to book", ["P_B"]),
    ("EV_EBITDA", "ev_ebitda", "EV / EBITDA", []),
    ("ROE", "roe", "Return on equity, %", []),
    ("ROCE", "roce", "Return on capital employed, %", []),
    ("DE", "de", "Debt to equity as a ratio (0.5 = 50%)", ["D_E", "DEBT_EQUITY"]),
    ("SALES_CAGR", "sales_cagr_3y", "3-year sales CAGR, %", ["SALES_GROWTH"]),
    ("PROFIT_CAGR", "profit_cagr_3y", "3-year net profit CAGR, %", ["PROFIT_GROWTH"]),
    ("OPM", "opm", "Operating profit margin, %", []),
    ("FCF", "fcf_cr", "Free cash flow in Rs crore", []),
    ("FCF_IMPROVING", "fcf_improving", "True if FCF rose versus last year", []),
    ("DIV_YIELD", "div_yield", "Dividend yield, %", ["DIVIDEND_YIELD"]),
    ("PROMOTER", "promoter", "Promoter / insider holding, %", ["PROMOTER_HOLDING"]),
    ("DIST_52W_HIGH", "dist_52w_high", "% from 52-week high (0 = at high, -20 = 20% below)", ["DIST_HIGH"]),
    ("DIST_52W_LOW", "dist_52w_low", "% above 52-week low", ["DIST_LOW"]),
    ("RSI", "rsi", "RSI (14-day)", []),
    ("DMA50_GAP", "dma50_gap", "% price is above (+) or below (-) its 50-day average", ["VS_DMA50"]),
    ("DMA200_GAP", "dma200_gap", "% price is above (+) or below (-) its 200-day average", ["VS_DMA200"]),
    ("ABOVE_DMA50", "above_dma50", "True if price is above the 50-day average", []),
    ("ABOVE_DMA200", "above_dma200", "True if price is above the 200-day average", []),
    ("GOLDEN_CROSS", "golden_cross", "True if the 50-day average is above the 200-day", []),
    ("CAP", "cap", "Large, Mid or Small", ["CAP_CLASS"]),
    ("SECTOR", "sector", "Sector name, e.g. SECTOR = 'Financial Services'", []),
    ("SYMBOL", "symbol", "NSE symbol, e.g. SYMBOL = 'TCS'", []),
    ("NAME", "name", "Company name", []),
]
FIELD_ALIASES = {}
for _name, _key, _desc, _extra in FIELDS:
    for _alias in [_name, *_extra]:
        FIELD_ALIASES[_alias] = _key

_TOKEN = re.compile(
    r"""\s*(?:
        (?P<op>>=|<=|==|!=|>|<|=)
      | (?P<num>-?\d+(?:\.\d+)?)
      | '(?P<s1>[^']*)'
      | "(?P<s2>[^"]*)"
      | (?P<ident>[A-Za-z_][A-Za-z0-9_]*)
      | (?P<punct>[(),])
    )""",
    re.VERBOSE,
)


def tokenize(text):
    tokens, pos, text = [], 0, text.rstrip()
    while pos < len(text):
        m = _TOKEN.match(text, pos)
        if not m:
            bad = text[pos:].lstrip()[:1]
            raise QueryError(f"Unexpected character '{bad}'")
        pos = m.end()
        if m.group("op"):
            tokens.append(("op", m.group("op")))
        elif m.group("num") is not None:
            tokens.append(("num", m.group("num")))
        elif m.group("s1") is not None:
            tokens.append(("str", m.group("s1")))
        elif m.group("s2") is not None:
            tokens.append(("str", m.group("s2")))
        elif m.group("ident"):
            tokens.append(("ident", m.group("ident")))
        else:
            tokens.append(("punct", m.group("punct")))
    return tokens


class Parser:
    def __init__(self, tokens):
        self.t, self.i = tokens, 0

    def peek(self):
        return self.t[self.i] if self.i < len(self.t) else (None, None)

    def next(self):
        tok = self.peek()
        self.i += 1
        return tok

    def kw(self, word):
        k, v = self.peek()
        return k == "ident" and v.upper() == word

    def expect(self, ch):
        k, v = self.next()
        if not (k == "punct" and v == ch):
            raise QueryError(f"Expected '{ch}'" + ("" if k is None else f" but found '{v}'"))

    def parse(self):
        if not self.t:
            raise QueryError("Query is empty")
        node = self.or_()
        if self.i < len(self.t):
            raise QueryError(f"Unexpected '{self.peek()[1]}'")
        return node

    def or_(self):
        node = self.and_()
        while self.kw("OR"):
            self.next()
            node = ("or", node, self.and_())
        return node

    def and_(self):
        node = self.not_()
        while self.kw("AND"):
            self.next()
            node = ("and", node, self.not_())
        return node

    def not_(self):
        if self.kw("NOT"):
            self.next()
            return ("not", self.not_())
        return self.cmp()

    def cmp(self):
        left = self.atom()
        k, v = self.peek()
        if k == "op":
            self.next()
            return ("cmp", v, left, self.atom())
        if self.kw("IN"):
            self.next()
            self.expect("(")
            items = [self.atom()]
            while self.peek() == ("punct", ","):
                self.next()
                items.append(self.atom())
            self.expect(")")
            return ("in", left, items)
        return left

    def atom(self):
        k, v = self.next()
        if k == "num":
            return ("const", float(v))
        if k == "str":
            return ("const", v)
        if k == "punct" and v == "(":
            node = self.or_()
            self.expect(")")
            return node
        if k == "ident":
            up = v.upper()
            if up == "TRUE":
                return ("const", True)
            if up == "FALSE":
                return ("const", False)
            if up in FIELD_ALIASES:
                return ("field", FIELD_ALIASES[up])
            raise QueryError(f"Unknown field '{v}'")
        raise QueryError("Query ended unexpectedly" if k is None else f"Unexpected '{v}'")


def _norm(v):
    return v.lower() if isinstance(v, str) else v


def ev(node, rec):
    """Evaluate the AST for one record. Returns True / False / None (unknown)."""
    kind = node[0]
    if kind == "const":
        return node[1]
    if kind == "field":
        return rec.get(node[1])
    if kind == "not":
        v = ev(node[1], rec)
        return None if v is None else (not v)
    if kind == "and":
        a = ev(node[1], rec)
        if a is False:
            return False
        b = ev(node[2], rec)
        if b is False:
            return False
        return None if (a is None or b is None) else True
    if kind == "or":
        a = ev(node[1], rec)
        if a is True:
            return True
        b = ev(node[2], rec)
        if b is True:
            return True
        return None if (a is None or b is None) else False
    if kind == "cmp":
        _, op, ln, rn = node
        a, b = ev(ln, rec), ev(rn, rec)
        if a is None or b is None:
            return None
        if isinstance(a, str) or isinstance(b, str):
            a, b = str(_norm(a)), str(_norm(b))
        if op in ("=", "=="):
            return a == b
        if op == "!=":
            return a != b
        return {">": a > b, ">=": a >= b, "<": a < b, "<=": a <= b}[op]
    if kind == "in":
        a = ev(node[1], rec)
        if a is None:
            return None
        return _norm(a) in [_norm(ev(n, rec)) for n in node[2]]
    raise QueryError("Bad query")


def compile_query(text):
    return Parser(tokenize(text)).parse()


# ----------------------------------------------------------------------------
# Sidebar filters
# ----------------------------------------------------------------------------
def apply_filters(records, args):
    def num(key):
        v = (args.get(key) or "").strip()
        try:
            return float(v) if v else None
        except ValueError:
            return None

    def multi(key):
        return [x for x in (args.get(key) or "").split(",") if x]

    caps, sectors = multi("cap"), multi("sector")
    fcf_modes, trend = multi("fcf"), multi("trend")

    near_high = num("near_high")
    peg_max, pb_max, ev_max = num("peg_max"), num("pb_max"), num("evebitda_max")

    # (record field, minimum, maximum)
    ranges = [
        ("pe", num("pe_min"), num("pe_max")),
        # A negative PEG / P/B / EV-EBITDA is not "cheap", so a max filter implies a floor of 0.
        ("peg", 0 if peg_max is not None else None, peg_max),
        ("pb", 0 if pb_max is not None else None, pb_max),
        ("ev_ebitda", 0 if ev_max is not None else None, ev_max),
        ("roe", num("roe_min"), None),
        ("roce", num("roce_min"), None),
        ("de", None, num("de_max")),
        ("sales_cagr_3y", num("sales_min"), None),
        ("profit_cagr_3y", num("profit_min"), None),
        ("opm", num("opm_min"), None),
        ("div_yield", num("divy_min"), None),
        ("promoter", num("promoter_min"), None),
        ("dist_52w_high", -abs(near_high) if near_high is not None else None, None),
        ("rsi", num("rsi_min"), num("rsi_max")),
    ]
    ranges = [r for r in ranges if r[1] is not None or r[2] is not None]

    trend_fields = {"above50": "above_dma50", "above200": "above_dma200", "golden": "golden_cross"}

    out = []
    for r in records:
        if caps and r.get("cap") not in caps:
            continue
        if sectors and r.get("sector") not in sectors:
            continue
        if fcf_modes:
            fcf = r.get("fcf_cr")
            ok = (
                ("positive" in fcf_modes and fcf is not None and fcf > 0)
                or ("negative" in fcf_modes and fcf is not None and fcf < 0)
                or ("improving" in fcf_modes and r.get("fcf_improving") is True)
            )
            if not ok:
                continue
        # Trend chips are cumulative: every selected condition must hold.
        if any(r.get(trend_fields[t]) is not True for t in trend if t in trend_fields):
            continue
        passed = True
        for field, lo, hi in ranges:
            v = r.get(field)
            if v is None or (lo is not None and v < lo) or (hi is not None and v > hi):
                passed = False
                break
        if passed:
            out.append(r)
    return out


def status_payload():
    return {
        "refreshing": state["refreshing"],
        "done": state["done"],
        "total": state["total"],
        "updated_at": state["updated_at"],
        "error": state["error"],
        "loaded": len(state["records"]),
    }


# ----------------------------------------------------------------------------
# Monthly growth: which stocks rose in a chosen calendar month, year after year
# ----------------------------------------------------------------------------
SEASON_CSV = CACHE_DIR / "monthly_returns_10y.csv"
SEASON_META = CACHE_DIR / "monthly_returns_10y_meta.json"
SEASON_TTL_HOURS = 24
SEASON_TOP_N = 12
SEASON_MAX_YEARS = 8        # longest look-back offered; 10 years of prices are downloaded to cover it

season = {"monthly": None, "meta": {}, "updated_at": None, "loading": False, "error": None}
season_lock = threading.Lock()


def season_load_cache():
    if not (SEASON_CSV.exists() and SEASON_META.exists()):
        return False
    try:
        df = pd.read_csv(SEASON_CSV, index_col=0)
        df.index = pd.PeriodIndex(df.index, freq="M")
        meta = json.loads(SEASON_META.read_text())
        season.update(monthly=df, meta=meta["meta"], updated_at=meta["updated_at"])
        return True
    except Exception as e:
        log.warning("Bad monthly cache: %s", e)
        return False


def season_is_stale():
    if not season["updated_at"]:
        return True
    age = datetime.now(timezone.utc) - datetime.fromisoformat(season["updated_at"])
    return age.total_seconds() > SEASON_TTL_HOURS * 3600


def _monthly_returns(raw):
    """Daily prices -> one return per month, in %, one column per symbol.

    Return = (last trading day's close / first trading day's open - 1) * 100.
    If a day has no usable open price, that day's close is used instead.
    """
    opens, closes = raw["Open"], raw["Close"]
    if isinstance(closes, pd.Series):
        opens, closes = opens.to_frame(), closes.to_frame()
    idx = pd.DatetimeIndex(closes.index)
    if idx.tz is not None:
        idx = idx.tz_localize(None)
    month = idx.to_period("M")

    # Zero or negative opens are bad data. Fill them with the same day's close first,
    # so the month still starts on its first trading day.
    opens = opens.where(opens > 0).fillna(closes)
    entry = opens.groupby(month).first()
    exit_ = closes.groupby(month).last()
    out = (exit_ / entry - 1) * 100
    out.index = pd.PeriodIndex(out.index, freq="M")
    return out


def season_refresh_worker():
    try:
        universe = load_universe()
        meta = {r["symbol"]: {"name": r["name"], "sector": r["sector"]} for r in universe.to_dict("records")}
        symbols = list(meta)

        frames = []
        for i in range(0, len(symbols), 50):
            tickers = [s + ".NS" for s in symbols[i:i + 50]]
            for attempt in range(3):
                try:
                    # auto_adjust=True: prices already include splits and dividends
                    raw = yf.download(tickers, period="10y", interval="1d",
                                      auto_adjust=True, progress=False, threads=True)
                    frame = _monthly_returns(raw)
                    if len(frame):
                        frames.append(frame)
                        break
                except Exception as e:
                    log.warning("Monthly download failed (try %d): %s", attempt + 1, e)
                time.sleep(2 * (attempt + 1))

        if not frames:
            raise RuntimeError("Yahoo returned no monthly price data. Try again in a few minutes.")

        close = pd.concat(frames, axis=1).sort_index()
        close = close.iloc[1:]                           # first month of the download may be partial
        close.columns = [str(c).removesuffix(".NS") for c in close.columns]
        close = close.loc[:, ~close.columns.duplicated()].dropna(axis=1, how="all")

        CACHE_DIR.mkdir(exist_ok=True)
        out = close.copy()
        out.index = out.index.astype(str)
        out.to_csv(SEASON_CSV)
        updated = datetime.now(timezone.utc).isoformat()
        SEASON_META.write_text(json.dumps({"updated_at": updated, "meta": meta}))
        season.update(monthly=close, meta=meta, updated_at=updated, error=None)
        log.info("Monthly returns loaded for %d stocks", close.shape[1])
    except Exception as e:
        log.exception("Monthly refresh failed")
        season["error"] = str(e)
    finally:
        season["loading"] = False


def start_season_refresh():
    with season_lock:
        if season["loading"]:
            return False
        season["loading"] = True
        season["error"] = None
    threading.Thread(target=season_refresh_worker, daemon=True).start()
    return True


def compute_seasonality(monthly, meta, month, years):
    """Top stocks for one calendar month over the last `years` finished years.

    `monthly` holds each month's % return, first trading day open to last trading day close.
    """
    current = pd.Period(datetime.now(), freq="M")
    returns = monthly.sort_index()                       # already % return per month
    finished = returns[returns.index < current]            # a month still in progress is left out
    picked = finished[finished.index.month == month].tail(years)

    base = {"month": month, "years": years, "results": [], "eligible": 0, "year_labels": []}
    if len(picked) < years:
        base["message"] = (f"Only {len(picked)} year(s) of history are available for this month. "
                           "Try a shorter look-back.")
        return base

    full = picked.dropna(axis=1, how="any")                # needs a value in every selected year
    newest_first = list(full.index[::-1])
    stats = pd.DataFrame({
        "avg": full.mean(),
        "up": (full > 0).sum(),
        "worst": full.min(),
    }).sort_values(["up", "avg"], ascending=False).head(SEASON_TOP_N)

    results = []
    for rank, (symbol, row) in enumerate(stats.iterrows(), start=1):
        info = meta.get(symbol, {})
        results.append({
            "rank": rank,
            "symbol": symbol,
            "name": info.get("name", symbol),
            "sector": info.get("sector"),
            "up_years": int(row["up"]),
            "avg": clean(row["avg"]),
            "worst": clean(row["worst"]),
            "returns": [clean(full.loc[p, symbol]) for p in newest_first],
        })
    base.update(results=results, eligible=int(full.shape[1]),
                year_labels=[str(p.year) for p in newest_first])
    return base


# ----------------------------------------------------------------------------
# Routes
# ----------------------------------------------------------------------------
@app.get("/")
def index():
    return send_from_directory(BASE, "index.html")


@app.get("/api/meta")
def meta():
    sectors = sorted({r["sector"] for r in state["records"] if r.get("sector")})
    return jsonify({
        "sectors": sectors,
        "status": status_payload(),
        "cap_rules": {"large_min_cr": LARGE_CAP_MIN_CR, "mid_min_cr": MID_CAP_MIN_CR},
        "query_fields": [{"name": n, "desc": d} for n, _k, d, _e in FIELDS],
    })


@app.get("/api/status")
def status():
    return jsonify(status_payload())


@app.get("/api/screen")
def screen():
    q = (request.args.get("q") or "").strip()
    try:
        ast = compile_query(q) if q else None
        results = apply_filters(list(state["records"]), request.args)
        if ast is not None:
            results = [r for r in results if ev(ast, r) is True]
    except QueryError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify({"count": len(results), "universe": len(state["records"]),
                    "results": results, "status": status_payload()})


def watchlist_payload():
    by_symbol = {r["symbol"]: r for r in state["records"]}
    with watch_lock:
        symbols = list(watchlist)
    return {
        "symbols": symbols,
        "results": [by_symbol[s] for s in symbols if s in by_symbol],
        "missing": [s for s in symbols if s not in by_symbol],   # saved, but no data loaded yet
        "status": status_payload(),
    }


@app.get("/api/watchlist")
def get_watchlist():
    return jsonify(watchlist_payload())


@app.post("/api/watchlist")
def add_to_watchlist():
    symbol = str((request.get_json(silent=True) or {}).get("symbol", "")).strip().upper()
    if not SYMBOL_RE.match(symbol):
        return jsonify({"error": "Invalid symbol"}), 400
    known = {r["symbol"] for r in state["records"]}
    if known and symbol not in known:
        return jsonify({"error": f"{symbol} is not in the NIFTY 200 data"}), 404
    with watch_lock:
        if symbol not in watchlist:
            watchlist.append(symbol)
            save_watchlist(watchlist)
    return jsonify(watchlist_payload())


@app.delete("/api/watchlist")
def remove_from_watchlist():
    symbol = (request.args.get("symbol") or "").strip().upper()
    with watch_lock:
        if symbol in watchlist:
            watchlist.remove(symbol)
            save_watchlist(watchlist)
    return jsonify(watchlist_payload())


@app.get("/api/seasonality")
def seasonality():
    try:
        month, years = int(request.args.get("month", "")), int(request.args.get("years", ""))
    except ValueError:
        return jsonify({"error": "month and years must be numbers"}), 400
    if not (1 <= month <= 12 and 1 <= years <= SEASON_MAX_YEARS):
        return jsonify({"error": f"month must be 1-12 and years must be 1-{SEASON_MAX_YEARS}"}), 400

    if season["monthly"] is None:
        if season["loading"]:
            return jsonify({"loading": True, "results": []})
        if season["error"] and not request.args.get("retry"):
            return jsonify({"loading": False, "error": season["error"], "results": []})
        start_season_refresh()
        return jsonify({"loading": True, "results": []})

    if season_is_stale() and not season["loading"]:
        start_season_refresh()                              # refresh in the background, serve cache now
    out = compute_seasonality(season["monthly"], season["meta"], month, years)
    out.update(loading=False, updated_at=season["updated_at"])
    return jsonify(out)


@app.post("/api/refresh")
def refresh():
    started = start_refresh()
    return jsonify({"started": started, "status": status_payload()})


def boot():
    """Load cached data and start a refresh. Runs on import, so gunicorn gets it too."""
    if load_cache():
        log.info("Loaded %d cached stocks", len(state["records"]))
    if cache_is_stale():
        start_refresh()
    if season_load_cache():
        log.info("Loaded cached monthly prices for %d stocks", season["monthly"].shape[1])


if not os.environ.get("SCREENER_BUILD"):   # build.py fetches the data itself
    boot()

if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5001, debug=False)
