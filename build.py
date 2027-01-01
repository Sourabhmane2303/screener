"""Fetch the data once and write the static website into _site/ (run by GitHub Actions)."""
import json
import os
import shutil
import sys

os.environ["SCREENER_BUILD"] = "1"
import app  # noqa: E402


def write(name, data):
    (OUT / "data" / name).write_text(json.dumps(data, allow_nan=False))


OUT = app.BASE / "_site"
(OUT / "data").mkdir(parents=True, exist_ok=True)

app.refresh_worker()
if app.state["error"]:
    sys.exit(f"Stock refresh failed: {app.state['error']}")

app.season_refresh_worker()
if app.season["error"]:
    sys.exit(f"Monthly refresh failed: {app.season['error']}")
total = len(app.load_universe())
if app.season["monthly"].shape[1] < total // 2:
    sys.exit("Monthly refresh returned less than half the stocks")

records = app.state["records"]
with app.app.app_context():
    meta = app.meta().get_json()

write("stocks.json", {"updated_at": app.state["updated_at"], "records": records})
write("meta.json", meta)

# Every month / look-back combination is worked out here, so the browser only looks it up.
seasons = {}
for month in range(1, 13):
    for years in range(1, app.SEASON_MAX_YEARS + 1):
        out = app.compute_seasonality(app.season["monthly"], app.season["meta"], month, years)
        out.update(loading=False, updated_at=app.season["updated_at"])
        seasons[f"{month}-{years}"] = out
write("seasonality.json", seasons)

for name in ("index.html", "static-api.js"):
    shutil.copy(app.BASE / name, OUT / name)
print(f"Built site with {len(records)} stocks")
