"""
fetch_rent_monthly.py
---------------------
Monthly residential rents for the popular areas, from ADREC's
"Average Annual Rents Over Time" chart (Leases tab). Writes
  static/data/rent_monthly.json              (rental tab)
  static/data/abu-dhabi-monthly-rents.xlsx   (download)

Values are ADREC's rolling average of annual rent in AED, per month.
"""

import json
import os
import sys
from datetime import datetime, timezone

import pandas as pd
from playwright.sync_api import sync_playwright

from fetch_adrec import ADREC_URL

OUT_JSON = "static/data/rent_monthly.json"
OUT_XLSX = "static/data/abu-dhabi-monthly-rents.xlsx"
# ADREC serves an empty page to the default headless identity.
USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")

AREAS = ["Al Reem Island", "Yas Island", "Al Saadiyat Island",
         "Al Rahah", "Khalifa City", "Al Reef"]
TYPES = ["apartment", "villa"]
LAYOUTS = ["studio", "1 bed", "2 beds", "3 beds", "4 beds", "5 beds", "5+ beds", "6+ beds"]

# Runs the page's own request helper, so no credentials are handled here.
QUERY_JS = """([district, propertyType, propertyLayout]) =>
    MD.fetchAPI(MD.API.ENDPOINTS.AVERAGE_ANNUAL_RENT, {
        municipality: 'all', district, propertyType, propertyLayout,
        statisticTimeAggregation: 'monthly', language: 'en'
    })"""


def fetch() -> pd.DataFrame:
    rows = []
    with sync_playwright() as p:
        kwargs = {"headless": True}
        if os.environ.get("ADREC_USE_SYSTEM_CHROME") == "1":
            kwargs["channel"] = "chrome"
        browser = p.chromium.launch(**kwargs)
        page = browser.new_page(user_agent=USER_AGENT)
        page.goto(ADREC_URL, wait_until="networkidle", timeout=120_000)
        page.wait_for_function("() => typeof MD !== 'undefined' && !!MD.fetchAPI", timeout=60_000)
        for area in AREAS:
            for ptype in TYPES:
                for layout in LAYOUTS:
                    for r in page.evaluate(QUERY_JS, [area, ptype, layout]) or []:
                        if r.get("rolling_average") is None:
                            continue
                        rows.append((r["end_of_period"][:7], area, ptype, layout,
                                     round(r["rolling_average"])))
                    page.wait_for_timeout(300)  # be gentle with ADREC
            print(f"  {area}: done ({len(rows):,} rows so far)")
        browser.close()
    return pd.DataFrame(rows, columns=["month", "area", "type", "layout", "rent"])


def check(df: pd.DataFrame) -> None:
    """Refuse to overwrite good data with a partial download."""
    missing = [a for a in AREAS if a not in set(df["area"])]
    if missing:
        sys.exit(f"No rents returned for {', '.join(missing)} — keeping the old files.")
    if df.duplicated(["month", "area", "type", "layout"]).any():
        sys.exit("ADREC returned more than one value per month — check the query.")
    if os.path.exists(OUT_JSON):
        with open(OUT_JSON, encoding="utf-8") as f:
            old = len(json.load(f)["rows"])
        if len(df) < 0.9 * old:
            sys.exit(f"Only {len(df):,} rows against {old:,} stored — keeping the old files.")


def write(df: pd.DataFrame) -> None:
    with open(OUT_JSON, "w", encoding="utf-8") as f:
        json.dump({"lastUpdated": datetime.now(timezone.utc).isoformat(),
                   "rows": df.values.tolist()}, f, separators=(",", ":"))

    order = {name: i for i, name in enumerate(LAYOUTS)}
    with pd.ExcelWriter(OUT_XLSX, engine="openpyxl") as xl:
        note = pd.DataFrame({"About": [
            "Source: ADREC dashboard, Leases, Average Annual Rents Over Time (monthly).",
            "Figures are ADREC's rolling average of annual rent, in AED.",
            "Blank cells: ADREC publishes no figure for that combination.",
            f"Updated {datetime.now(timezone.utc):%d %B %Y}.",
        ]})
        note.to_excel(xl, sheet_name="About", index=False)
        for area in AREAS:
            wide = df[df["area"] == area].pivot(index="month", columns=["type", "layout"], values="rent")
            wide = wide[sorted(wide.columns, key=lambda c: (c[0], order[c[1]]))]
            wide.columns = [f"{t.title()} · {'Studio' if l == 'studio' else l}" for t, l in wide.columns]
            wide.index.name = "Month"
            wide.to_excel(xl, sheet_name=area)
        df.rename(columns=str.title).rename(columns={"Rent": "Annual rent (AED)"}) \
          .to_excel(xl, sheet_name="All data", index=False)
        for ws in xl.book.worksheets:
            ws.freeze_panes = "B2"
            for col in ws.columns:
                ws.column_dimensions[col[0].column_letter].width = 22
                for cell in col[1:]:
                    if isinstance(cell.value, (int, float)):
                        cell.number_format = "#,##0"
        xl.book["About"].column_dimensions["A"].width = 90


if __name__ == "__main__":
    data = fetch()
    check(data)
    write(data)
    print(f"Wrote {len(data):,} rows, {data['month'].min()} to {data['month'].max()}")
