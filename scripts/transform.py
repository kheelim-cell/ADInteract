"""
transform.py
------------
Reads the raw ADREC CSV (scripts/data/adrec_raw.csv), cleans and
transforms it, then writes:
  - static/data/transactions.parquet   (ZSTD compressed, DuckDB-WASM compatible)
  - static/data/meta.json              (row count, date range, dropdown lists)

Two modes:
  - Incremental (default): if an existing parquet is present, the CSV's date
    range replaces the same range in the parquet; other dates are untouched.
  - Full rebuild: pass --full or delete the existing parquet to rebuild from
    the CSV alone (used for backfills or schema changes).

Transformations applied:
  - SQM → SQFT  (× 10.7639)
  - AED/sqm → AED/sqft
  - Dates parsed to ISO 8601 (YYYY-MM-DD)
  - property_type lowercased and normalised
  - layout mapped to standard labels (studio, 1 bed, 2 beds …)
  - sale_type mapped to: off-plan | ready | court-mandated
  - Rows with no sale_date or price_aed dropped
  - Only the 6 allowed property types retained
"""

import json
import os
import sys
from datetime import datetime, timezone

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

INPUT_CSV       = "scripts/data/adrec_raw.csv"
OUTPUT_PARQUET  = "static/data/transactions.parquet"
OUTPUT_META     = "static/data/meta.json"

SQM_TO_SQFT = 10.7639

ALLOWED_PROPERTY_TYPES = {
    "apartment",
    "duplex",
    "townhouse / attached villa",
    "villa",
    "office",
    "retail",
}

# Flexible column mapping — first match wins (case-insensitive)
COLUMN_MAP: dict[str, list[str]] = {
    "sale_date":     ["Sale Application Date", "Registration Date", "Registration",
                      "Date", "Transaction Date"],
    "district":      ["District"],
    "community":     ["Community"],
    "project_name":  ["Project Name", "Project"],
    "asset_class":   ["Asset Class", "Asset Type"],
    "property_type": ["Property Type"],
    "layout":        ["Property Layout", "Layout"],
    "area_sqm":      ["Property Sold Area (SQM)", "Property Sold Area", "Sold Area (sqm)",
                      "Sold Area", "Built-up Area (sqm)"],
    "land_area_sqm": ["Land Plot Ground Area (SQM)", "Land Plot Ground Area",
                      "Plot Area (sqm)", "Plot Area", "Land Area (sqm)"],
    "price_aed":     ["Property Sale Price (AED)", "Property Sale Price",
                      "Sale Price", "Price (AED)", "Price"],
    "sold_share":    ["Property Sold Share", "Sold Share", "Share"],
    "rate_aed_sqm":  ["Rate (AED per SQM)", "Rate ( ب /sqm )", "Rate (AED/sqm)",
                      "Rate ( Ð /sqm )", "Rate (D /sqm)", "Rate"],
    "sale_type":     ["Sale Application Type", "Sale Type"],
    "sale_sequence": ["Sale Sequence", "Sequence"],
}

LAYOUT_MAP = {
    "studio": "studio",
    "0": "studio",
    "1": "1 bed",   "1 bed": "1 bed",   "1br": "1 bed",   "1 bedroom": "1 bed",
    "2": "2 beds",  "2 beds": "2 beds",  "2br": "2 beds",  "2 bedrooms": "2 beds",
    "3": "3 beds",  "3 beds": "3 beds",  "3br": "3 beds",  "3 bedrooms": "3 beds",
    "4": "4 beds",  "4 beds": "4 beds",  "4br": "4 beds",  "4 bedrooms": "4 beds",
    "5": "5 beds",  "5 beds": "5 beds",  "5br": "5 beds",  "5 bedrooms": "5 beds",
}


def find_col(df: pd.DataFrame, candidates: list[str]) -> str | None:
    lower_map = {c.lower().strip(): c for c in df.columns}
    for cand in candidates:
        match = lower_map.get(cand.lower().strip())
        if match:
            return match
    return None


def normalise_layout(v) -> str:
    if pd.isna(v):
        return "unclassified"
    s = str(v).strip().lower()
    if s in ("", "nan", "unclassified", "n/a", "none"):
        return "unclassified"
    if s in LAYOUT_MAP:
        return LAYOUT_MAP[s]
    # 6+ bedrooms
    try:
        n = int(s.split()[0])
        if n >= 6:
            return "6+ beds"
        if n == 0:
            return "studio"
        return f"{n} bed{'s' if n > 1 else ''}"
    except (ValueError, IndexError):
        pass
    return s


def normalise_sale_type(v) -> str:
    if pd.isna(v):
        return "unknown"
    s = str(v).strip().lower()
    if "off" in s or "plan" in s:
        return "off-plan"
    if "ready" in s or "complet" in s or "resale" in s or "second" in s:
        return "ready"
    if "court" in s or "mandated" in s or "judicial" in s:
        return "court-mandated"
    return s


def normalise_sequence(v) -> str:
    if pd.isna(v):
        return "unknown"
    s = str(v).strip().lower()
    if "primary" in s or "first" in s or "1st" in s or "new" in s:
        return "primary"
    if "secondary" in s or "resale" in s or "second" in s:
        return "secondary"
    return s


def apply_outlier_filters(df: pd.DataFrame) -> pd.DataFrame:
    """
    Drop rows that don't reflect a genuine market-rate sale:
      - Nominal / gift-transfer prices  (price < AED 50,000, or rate < AED 100/sqft)
      - Implausible data-entry errors   (price > AED 100M, or rate > AED 20,000/sqft)
      - Court-mandated (forced/distressed) sales — real, but not market-rate
      - Partial-share sales — recorded price may reflect only the fractional
        share, not the full property value

    Comparisons against a NaN (e.g. rate_per_sqft on a row with no area) evaluate
    to False in pandas, so rows with missing values are never dropped by that
    specific condition — only rows with an actual out-of-range value are.
    """
    before = len(df)

    nominal   = (df["price_aed"] < 50_000) | (df["rate_per_sqft"] < 100)
    implausible = (df["price_aed"] > 100_000_000) | (df["rate_per_sqft"] > 20_000)
    court_mandated = df["sale_type"] == "court-mandated"
    partial_share   = df["sold_share"] < 1

    drop_mask = nominal | implausible | court_mandated | partial_share
    print(f"  Outlier filter: nominal={nominal.sum():,}  implausible={implausible.sum():,}  "
          f"court-mandated={court_mandated.sum():,}  partial-share={partial_share.sum():,}  "
          f"(overlaps mean these don't simply add up)")

    cleaned = df[~drop_mask].reset_index(drop=True)
    print(f"  Outlier filter: dropped {before - len(cleaned):,} rows. Remaining: {len(cleaned):,}")
    return cleaned


def build_meta(final: pd.DataFrame) -> dict:
    def clean_list(series: pd.Series) -> list:
        return sorted({
            str(v).strip()
            for v in series.dropna().unique()
            if str(v).strip() not in ("", "nan", "None")
        })

    return {
        "lastUpdated": datetime.now(timezone.utc).isoformat(),
        "rowCount":    int(len(final)),
        "dateRange": {
            "min": str(final["sale_date"].min().date()),
            "max": str(final["sale_date"].max().date()),
        },
        "districts":     clean_list(final["district"]),
        "communities":   clean_list(final["community"]),
        "propertyTypes": clean_list(final["property_type"]),
        "layouts":       clean_list(final["layout"]),
        "projects":      clean_list(final["project_name"]),
    }


def replace_period(existing: pd.DataFrame, new: pd.DataFrame) -> pd.DataFrame:
    """
    Swap the period covered by a fresh export into the existing data. ADREC adds
    sales to past dates, so appending only newer dates loses them. Replacing the
    whole period picks them up without duplicating rows.
    """
    start, end = new["sale_date"].min(), new["sale_date"].max()
    inside = existing["sale_date"].between(start, end)
    if len(new) < 0.9 * inside.sum():
        sys.exit(f"Export for {start.date()} to {end.date()} has {len(new):,} rows but "
                 f"{inside.sum():,} are already stored. Looks truncated — not replacing.")
    print(f"  Replacing {start.date()} to {end.date()}: {inside.sum():,} stored → {len(new):,} fresh rows")
    for col in existing.columns:
        if col not in new.columns:
            new = new.assign(**{col: pd.NA})
    return pd.concat([existing[~inside], new[existing.columns]], ignore_index=True)


def load_existing_parquet() -> pd.DataFrame | None:
    """Load the existing parquet as a DataFrame, or return None if absent."""
    if not os.path.exists(OUTPUT_PARQUET):
        return None
    try:
        tbl = pq.read_table(OUTPUT_PARQUET)
        df = tbl.to_pandas()
        print(f"  Loaded existing parquet: {len(df):,} rows, max date {df['sale_date'].max().date()}")
        return df
    except Exception as exc:
        print(f"  Warning: could not load existing parquet ({exc}) — will do full rebuild")
        return None


def transform(full_rebuild: bool = False):
    os.makedirs("static/data", exist_ok=True)

    # ── Guard: CSV absent means fetch_adrec.py produced nothing (scraped failed) ──
    if not os.path.exists(INPUT_CSV):
        print(f"⚠ {INPUT_CSV} not found — ADREC fetch produced no file. Parquet unchanged.")
        return

    # ── Check for empty sentinel (fetch_adrec.py writes "" when up to date) ──
    if os.path.getsize(INPUT_CSV) == 0:
        print("CSV is empty sentinel — no new ADREC data to process. Parquet unchanged.")
        return

    print(f"Reading {INPUT_CSV}…")
    df = pd.read_csv(INPUT_CSV, low_memory=False)
    print(f"  Raw rows: {len(df):,}  |  Columns: {list(df.columns)}")

    # ── Map columns ────────────────────────────────────────────────────────
    mapped: dict[str, pd.Series] = {}
    for out_col, candidates in COLUMN_MAP.items():
        src = find_col(df, candidates)
        if src:
            mapped[out_col] = df[src]
            print(f"  {out_col:16s} ← '{src}'")
        else:
            mapped[out_col] = pd.Series([None] * len(df))
            print(f"  {out_col:16s} ← NOT FOUND  (tried: {candidates[:3]})")

    out = pd.DataFrame(mapped)

    # ── Parse dates ────────────────────────────────────────────────────────
    # Google Sheets Drive-export emits dates as M/D/YYYY (US locale), so
    # dayfirst=False is correct.  ADREC exports ISO (YYYY-MM-DD) which is
    # unambiguous regardless of this flag.
    out["sale_date"] = pd.to_datetime(
        out["sale_date"], dayfirst=False, errors="coerce"
    ).dt.date

    # ── Drop rows with no date / price ─────────────────────────────────────
    # Google Sheets exports numbers with thousands separators (e.g. "3,314,610")
    # Strip commas from all numeric columns before parsing.
    for num_col in ("price_aed", "area_sqm", "land_area_sqm", "sold_share", "rate_aed_sqm"):
        if num_col in out.columns:
            out[num_col] = (
                out[num_col]
                .astype(str)
                .str.replace(",", "", regex=False)
                .str.strip()
            )

    out["price_aed"] = pd.to_numeric(out["price_aed"], errors="coerce")

    # Diagnostic: show breakdown before dropping
    null_dates  = out["sale_date"].isna().sum()
    null_prices = out["price_aed"].isna().sum()
    print(f"  Null dates: {null_dates:,}  |  Null/zero prices: {null_prices:,}")

    before = len(out)
    out = out.dropna(subset=["sale_date", "price_aed"])
    out = out[out["price_aed"] > 0]
    print(f"  Dropped {before - len(out):,} rows (null date/price). Remaining: {len(out):,}")

    # Today's transactions are included — ADREC data is treated as confirmed.

    # ── Normalise property_type & filter to allowed set ───────────────────
    out["property_type"] = out["property_type"].astype(str).str.strip().str.lower()
    before = len(out)
    out = out[out["property_type"].isin(ALLOWED_PROPERTY_TYPES)]
    print(f"  Dropped {before - len(out):,} rows (excluded property types). Remaining: {len(out):,}")

    # ── Unit conversions ───────────────────────────────────────────────────
    out["area_sqft"]      = pd.to_numeric(out["area_sqm"],      errors="coerce") * SQM_TO_SQFT
    out["land_area_sqft"] = pd.to_numeric(out["land_area_sqm"], errors="coerce") * SQM_TO_SQFT

    # AED/sqft from rate column (rate_aed_sqm ÷ 10.7639)
    out["rate_per_sqft"] = pd.to_numeric(out["rate_aed_sqm"], errors="coerce") / SQM_TO_SQFT

    # Fallback: derive from price / area
    mask = out["rate_per_sqft"].isna() & out["area_sqft"].notna() & (out["area_sqft"] > 0)
    out.loc[mask, "rate_per_sqft"] = out.loc[mask, "price_aed"] / out.loc[mask, "area_sqft"]

    # ── Normalise categorical fields ───────────────────────────────────────
    out["layout"]        = out["layout"].apply(normalise_layout)
    out["sale_type"]     = out["sale_type"].apply(normalise_sale_type)
    out["sale_sequence"] = out["sale_sequence"].apply(normalise_sequence)

    # Clean strings
    for col in ("district", "community", "project_name", "asset_class"):
        out[col] = out[col].astype(str).str.strip().replace({"nan": "", "None": ""})

    # Title-case display strings: "AL REEM ISLAND" → "Al Reem Island"
    # Applied after strip/replace so empty strings are skipped cleanly.
    def _title(v: str) -> str:
        return v.title() if v else v

    for col in ("district", "community", "project_name"):
        out[col] = out[col].apply(_title)

    # ── Build final DataFrame ──────────────────────────────────────────────
    final = pd.DataFrame({
        "sale_date":      pd.to_datetime(out["sale_date"]),
        "district":       out["district"],
        "community":      out["community"],
        "project_name":   out["project_name"],
        "asset_class":    out["asset_class"],
        "property_type":  out["property_type"],
        "layout":         out["layout"],
        "area_sqft":      pd.to_numeric(out["area_sqft"],      errors="coerce"),
        "land_area_sqft": pd.to_numeric(out["land_area_sqft"], errors="coerce"),
        "price_aed":      pd.to_numeric(out["price_aed"],      errors="coerce"),
        "sold_share":     pd.to_numeric(out["sold_share"],      errors="coerce").fillna(1.0),
        "rate_per_sqft":  pd.to_numeric(out["rate_per_sqft"],  errors="coerce"),
        "sale_type":      out["sale_type"],
        "sale_sequence":  out["sale_sequence"],
    }).dropna(subset=["sale_date", "price_aed"])

    print(f"  Transformed new rows: {len(final):,}")

    # ── Incremental merge with existing parquet ────────────────────────────
    if not full_rebuild:
        existing = load_existing_parquet()
        if existing is not None:
            if len(final) == 0:
                print("  Export has no usable rows — parquet unchanged.")
                return
            final = replace_period(existing, final)
            print(f"  Combined row count: {len(final):,}")
        else:
            print("  No existing parquet found — doing full write.")

    print(f"  Final row count (before outlier filter): {len(final):,}")

    # ── Outlier filter (self-healing: runs on the full combined dataset, so any
    #    outliers still sitting in an older parquet get swept up too) ──────────
    final = apply_outlier_filters(final)

    # ── Write Parquet (ZSTD compressed) ────────────────────────────────────
    table = pa.Table.from_pandas(final, preserve_index=False)
    pq.write_table(table, OUTPUT_PARQUET, compression="zstd")
    size_mb = os.path.getsize(OUTPUT_PARQUET) / 1_048_576
    print(f"  Wrote {OUTPUT_PARQUET}  ({size_mb:.1f} MB)")

    # ── Write meta.json ────────────────────────────────────────────────────
    with open(OUTPUT_META, "w", encoding="utf-8") as f:
        json.dump(build_meta(final), f, ensure_ascii=False)
    print(f"  Wrote {OUTPUT_META}")
    print("Transform complete.")


if __name__ == "__main__":
    transform(full_rebuild="--full" in sys.argv)
