/* Answers the page's /api/... calls in the browser, using the JSON files built by build.py.
   The filter and query logic mirrors app.py. */
(() => {
const realFetch = window.fetch.bind(window);
const cache = {};
function load(name) {
  cache[name] ??= realFetch(`data/${name}.json`, { cache: "no-cache" }).then(r => {
    if (!r.ok) throw new Error("Missing data file: " + name);
    return r.json();
  }).catch(e => { delete cache[name]; throw e; });
  return cache[name];
}

/* ---------- query language ---------- */
class QueryError extends Error {}
const TOKEN = /\s*(?:(>=|<=|==|!=|>|<|=)|(-?\d+(?:\.\d+)?)|'([^']*)'|"([^"]*)"|([A-Za-z_][A-Za-z0-9_]*)|([(),]))/y;

function tokenize(text) {
  text = text.trimEnd();
  const out = [];
  let pos = 0;
  while (pos < text.length) {
    TOKEN.lastIndex = pos;
    const m = TOKEN.exec(text);
    if (!m) throw new QueryError(`Unexpected character '${text.slice(pos).trimStart()[0]}'`);
    pos = TOKEN.lastIndex;
    const i = [1, 2, 3, 4, 5, 6].find(n => m[n] !== undefined);
    out.push([[null, "op", "num", "str", "str", "ident", "punct"][i], m[i]]);
  }
  return out;
}

/* field name or alias -> record key (same list as FIELDS in app.py) */
const ALIASES = {};
`mcap_cr MCAP MARKET_CAP|price PRICE|pe PE|peg PEG|pb PB P_B|ev_ebitda EV_EBITDA|roe ROE|roce ROCE|de DE D_E DEBT_EQUITY|sales_cagr_3y SALES_CAGR SALES_GROWTH|profit_cagr_3y PROFIT_CAGR PROFIT_GROWTH|opm OPM|fcf_cr FCF|fcf_improving FCF_IMPROVING|div_yield DIV_YIELD DIVIDEND_YIELD|promoter PROMOTER PROMOTER_HOLDING|dist_52w_high DIST_52W_HIGH DIST_HIGH|dist_52w_low DIST_52W_LOW DIST_LOW|rsi RSI|dma50_gap DMA50_GAP VS_DMA50|dma200_gap DMA200_GAP VS_DMA200|above_dma50 ABOVE_DMA50|above_dma200 ABOVE_DMA200|golden_cross GOLDEN_CROSS|cap CAP CAP_CLASS|sector SECTOR|symbol SYMBOL|name NAME`
  .split("|").forEach(group => {
    const [key, ...names] = group.split(" ");
    names.forEach(n => ALIASES[n] = key);
  });

function compile(text) {
  const t = tokenize(text);
  let i = 0;
  const peek = () => t[i] || [null, null];
  const next = () => { const tok = peek(); i++; return tok; };
  const kw = w => peek()[0] === "ident" && peek()[1].toUpperCase() === w;
  const isPunct = c => peek()[0] === "punct" && peek()[1] === c;
  const expect = c => {
    const [k, v] = next();
    if (!(k === "punct" && v === c)) throw new QueryError(`Expected '${c}'` + (k === null ? "" : ` but found '${v}'`));
  };
  function or() { let n = and(); while (kw("OR")) { next(); n = ["or", n, and()]; } return n; }
  function and() { let n = not(); while (kw("AND")) { next(); n = ["and", n, not()]; } return n; }
  function not() { if (kw("NOT")) { next(); return ["not", not()]; } return cmp(); }
  function cmp() {
    const left = atom();
    if (peek()[0] === "op") { const op = next()[1]; return ["cmp", op, left, atom()]; }
    if (kw("IN")) {
      next(); expect("(");
      const items = [atom()];
      while (isPunct(",")) { next(); items.push(atom()); }
      expect(")");
      return ["in", left, items];
    }
    return left;
  }
  function atom() {
    const [k, v] = next();
    if (k === "num") return ["const", Number(v)];
    if (k === "str") return ["const", v];
    if (k === "punct" && v === "(") { const n = or(); expect(")"); return n; }
    if (k === "ident") {
      const up = v.toUpperCase();
      if (up === "TRUE") return ["const", true];
      if (up === "FALSE") return ["const", false];
      if (Object.hasOwn(ALIASES, up)) return ["field", ALIASES[up]];
      throw new QueryError(`Unknown field '${v}'`);
    }
    throw new QueryError(k === null ? "Query ended unexpectedly" : `Unexpected '${v}'`);
  }
  const node = or();
  if (i < t.length) throw new QueryError(`Unexpected '${peek()[1]}'`);
  return node;
}

const norm = v => typeof v === "string" ? v.toLowerCase() : v;
const truthy = v => Boolean(v);

/* true / false / null (unknown) */
function ev(node, rec) {
  const [kind] = node;
  if (kind === "const") return node[1];
  if (kind === "field") return rec[node[1]] ?? null;
  if (kind === "not") { const v = ev(node[1], rec); return v === null ? null : !truthy(v); }
  if (kind === "and" || kind === "or") {
    const stop = kind === "or";
    const a = ev(node[1], rec);
    if (a === stop) return stop;
    const b = ev(node[2], rec);
    if (b === stop) return stop;
    return a === null || b === null ? null : !stop;
  }
  if (kind === "cmp") {
    const [, op, ln, rn] = node;
    let a = ev(ln, rec), b = ev(rn, rec);
    if (a === null || b === null) return null;
    if (typeof a === "string" || typeof b === "string") { a = String(norm(a)); b = String(norm(b)); }
    else { a = Number(a); b = Number(b); }
    return { "=": a === b, "==": a === b, "!=": a !== b, ">": a > b, ">=": a >= b, "<": a < b, "<=": a <= b }[op];
  }
  const a = ev(node[1], rec);
  if (a === null) return null;
  const key = v => typeof v === "boolean" ? Number(v) : norm(v);
  return node[2].some(n => key(ev(n, rec)) === key(a));
}

/* ---------- sidebar filters ---------- */
function applyFilters(records, args) {
  const num = k => {
    const v = (args.get(k) || "").trim();
    return v && Number.isFinite(Number(v)) ? Number(v) : null;
  };
  const multi = k => (args.get(k) || "").split(",").filter(Boolean);
  const caps = multi("cap"), sectors = multi("sector"), fcfModes = multi("fcf"), trend = multi("trend");
  const nearHigh = num("near_high"), pegMax = num("peg_max"), pbMax = num("pb_max"), evMax = num("evebitda_max");
  const floor = max => max !== null ? 0 : null;
  const ranges = [
    ["pe", num("pe_min"), num("pe_max")],
    ["peg", floor(pegMax), pegMax],
    ["pb", floor(pbMax), pbMax],
    ["ev_ebitda", floor(evMax), evMax],
    ["roe", num("roe_min"), null],
    ["roce", num("roce_min"), null],
    ["de", null, num("de_max")],
    ["sales_cagr_3y", num("sales_min"), null],
    ["profit_cagr_3y", num("profit_min"), null],
    ["opm", num("opm_min"), null],
    ["div_yield", num("divy_min"), null],
    ["promoter", num("promoter_min"), null],
    ["dist_52w_high", nearHigh !== null ? -Math.abs(nearHigh) : null, null],
    ["rsi", num("rsi_min"), num("rsi_max")],
  ].filter(([, lo, hi]) => lo !== null || hi !== null);
  const trendFields = { above50: "above_dma50", above200: "above_dma200", golden: "golden_cross" };

  return records.filter(r => {
    if (caps.length && !caps.includes(r.cap)) return false;
    if (sectors.length && !sectors.includes(r.sector)) return false;
    if (fcfModes.length) {
      const f = r.fcf_cr ?? null;
      const ok = (fcfModes.includes("positive") && f !== null && f > 0)
        || (fcfModes.includes("negative") && f !== null && f < 0)
        || (fcfModes.includes("improving") && r.fcf_improving === true);
      if (!ok) return false;
    }
    if (trend.some(t => trendFields[t] && r[trendFields[t]] !== true)) return false;
    return ranges.every(([field, lo, hi]) => {
      const v = r[field] ?? null;
      return v !== null && (lo === null || v >= lo) && (hi === null || v <= hi);
    });
  });
}

/* ---------- watchlist: saved in each visitor's own browser ---------- */
let memoryList = [];
function getList() {
  try { const s = JSON.parse(localStorage.getItem("screener_watchlist")); if (Array.isArray(s)) return s; } catch (e) {}
  return memoryList;
}
function setList(list) {
  memoryList = list;
  try { localStorage.setItem("screener_watchlist", JSON.stringify(list)); } catch (e) {}
}

/* ---------- the "API" ---------- */
const reply = (body, status = 200) => new Response(JSON.stringify(body), { status });

async function handle(url, opts) {
  const u = new URL(url, location.href);
  const path = u.pathname, args = u.searchParams, method = (opts.method || "GET").toUpperCase();

  if (path === "/api/seasonality") {
    const all = await load("seasonality");
    return reply(all[`${args.get("month")}-${args.get("years")}`]);
  }

  const data = await load("stocks");
  const status = { refreshing: false, done: 0, total: 0, error: null,
                   updated_at: data.updated_at, loaded: data.records.length };

  if (path === "/api/meta") return reply({ ...(await load("meta")), status });

  if (path === "/api/screen") {
    const q = (args.get("q") || "").trim();
    try {
      const ast = q ? compile(q) : null;
      let results = applyFilters(data.records, args);
      if (ast) results = results.filter(r => ev(ast, r) === true);
      return reply({ count: results.length, universe: data.records.length, results, status });
    } catch (e) {
      if (e instanceof QueryError) return reply({ error: e.message }, 400);
      throw e;
    }
  }

  if (path === "/api/watchlist") {
    let list = getList();
    if (method === "POST") {
      const s = JSON.parse(opts.body).symbol;
      if (!list.includes(s)) setList(list = [...list, s]);
    } else if (method === "DELETE") {
      setList(list = list.filter(s => s !== args.get("symbol")));
    }
    const bySymbol = new Map(data.records.map(r => [r.symbol, r]));
    return reply({ symbols: list, results: list.filter(s => bySymbol.has(s)).map(s => bySymbol.get(s)),
                   missing: list.filter(s => !bySymbol.has(s)), status });
  }

  return reply({ error: "Not available on this site" }, 404);
}

window.fetch = (url, opts = {}) =>
  typeof url === "string" && url.startsWith("/api/") ? handle(url, opts) : realFetch(url, opts);
})();
