"""
Part 1 — Data profiling.

`profile()` is source-agnostic: it takes any DataFrame and returns a
JSON-serialisable quality summary. It reports what it finds and never
changes the data; deciding what to do about an issue is the cleaner's job.

Run directly to profile the three raw sources:
    python src/profiler.py
"""

from __future__ import annotations

import json
import re
from datetime import date, datetime
from pathlib import Path

import pandas as pd

from config import OUTPUT_DIR, SOURCES, read_raw

# A text column counts as a date column if its name says so, or if at least
# this share of its non-null values parse as a date in one of KNOWN_DATE_FORMATS.
DATE_PARSE_THRESHOLD = 0.8
DATE_NAME_HINT = re.compile(r"(date|_dt$|_at$|time)", re.IGNORECASE)
# Identifiers and codes are labels, not measures: a mean zip code means nothing.
CODE_NAME_HINT = re.compile(r"(_id$|^id$|_code$|zip)", re.IGNORECASE)

# Formats are tried in order; the first one that matches wins. A value such as
# 03/04/2026 cannot be told apart between US and EU order from the value alone,
# so the profiler only reports which *shapes* appear. The cleaner decides how to read them.
KNOWN_DATE_FORMATS = ("%Y-%m-%d", "%m/%d/%Y", "%d-%m-%Y")

# Text that would be a number once currency symbols and thousands separators are removed.
NUMERIC_TEXT = re.compile(r"^\s*-?\$?-?[\d,]*\.?\d+\s*$")


def _shape(value: str) -> str:
    """Reduce a value to its shape: digits become 9, letters become A. '0938' -> '9999'."""
    return re.sub(r"[A-Za-z]", "A", re.sub(r"\d", "9", value))


def _py(value):
    """Convert numpy/pandas scalars to plain Python so the result can go to JSON."""
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return None
    if hasattr(value, "item"):
        value = value.item()
    if isinstance(value, float):
        return round(value, 4)
    return value


def _parse_dates(series: pd.Series) -> pd.Series:
    """Parse each value against KNOWN_DATE_FORMATS; NaT where nothing matches."""
    parsed = pd.Series(pd.NaT, index=series.index, dtype="datetime64[ns]")
    for fmt in KNOWN_DATE_FORMATS:
        remaining = parsed.isna() & series.notna()
        if not remaining.any():
            break
        parsed[remaining] = pd.to_datetime(series[remaining], format=fmt, errors="coerce")
    return parsed


def _numeric_stats(values: pd.Series) -> dict:
    values = values.dropna()
    if values.empty:
        return {"min": None, "max": None, "mean": None, "zero_count": 0, "negative_count": 0}
    return {
        "min": _py(values.min()),
        "max": _py(values.max()),
        "mean": _py(values.mean()),
        "zero_count": int((values == 0).sum()),
        "negative_count": int((values < 0).sum()),
    }


def _profile_column(series: pd.Series, as_of: date) -> dict:
    n = len(series)
    nulls = int(series.isna().sum())
    col = {
        "dtype": str(series.dtype),
        "null_count": nulls,
        "null_pct": round(100 * nulls / n, 2) if n else 0.0,
        "distinct_count": int(series.nunique(dropna=True)),
    }
    non_null = series.dropna()

    # Numeric columns
    if pd.api.types.is_numeric_dtype(series) and not pd.api.types.is_bool_dtype(series):
        col["kind"] = "numeric"
        col.update(_numeric_stats(series))
        return col

    text = non_null.astype(str)
    col["blank_string_count"] = int((text.str.strip() == "").sum())
    col["top_value_shapes"] = {k: int(v) for k, v in text.map(_shape).value_counts().head(5).items()}

    # Date-like text columns
    parsed = _parse_dates(text) if len(text) else pd.Series(dtype="datetime64[ns]")
    parse_rate = parsed.notna().mean() if len(text) else 0.0
    if DATE_NAME_HINT.search(str(series.name)) or parse_rate >= DATE_PARSE_THRESHOLD:
        col["kind"] = "date"
        valid = parsed.dropna()
        col["date_parse_rate_pct"] = round(100 * parse_rate, 2)
        col["unparseable_count"] = int(parsed.isna().sum())
        col["min_date"] = valid.min().date().isoformat() if len(valid) else None
        col["max_date"] = valid.max().date().isoformat() if len(valid) else None
        col["future_date_count"] = int((valid.dt.date > as_of).sum())
        return col

    # Text that is mostly numbers, e.g. "$305.92" in an amount column: a mixed-type column
    numeric_text = text.str.match(NUMERIC_TEXT)
    is_code = bool(CODE_NAME_HINT.search(str(series.name)))
    if len(text) and not is_code and numeric_text.mean() >= DATE_PARSE_THRESHOLD:
        col["kind"] = "numeric_as_text"
        coerced = pd.to_numeric(text.str.replace(r"[$,\s]", "", regex=True), errors="coerce")
        col["non_plain_numeric_count"] = int(pd.to_numeric(text, errors="coerce").isna().sum())
        col.update(_numeric_stats(coerced))
        return col

    col["kind"] = "text"
    lengths = text.str.len()
    col["min_length"] = _py(lengths.min()) if len(text) else None
    col["max_length"] = _py(lengths.max()) if len(text) else None
    return col


def profile(df: pd.DataFrame, name: str, key_columns: list[str] | None = None,
            as_of: date | None = None) -> dict:
    """
    Return a quality summary for any DataFrame.

    key_columns: optional business key. Exact duplicate rows are always counted;
        rows that share a key but differ elsewhere (near-duplicates) are only
        visible when the key is given.
    as_of: reference date for the future-date check. Defaults to today.
    """
    as_of = as_of or date.today()
    report = {
        "name": name,
        "as_of": as_of.isoformat(),
        "row_count": int(len(df)),
        "column_count": int(df.shape[1]),
        "duplicate_row_count": int(df.duplicated().sum()) if len(df) else 0,
        "columns": {c: _profile_column(df[c], as_of) for c in df.columns},
    }
    if key_columns:
        report["key_columns"] = key_columns
        report["duplicate_key_count"] = int(df.duplicated(subset=key_columns).sum())
        # Keys that repeat with *different* attribute values. These are more dangerous
        # than exact copies, because dropping one silently picks a winner.
        distinct_rows = df.drop_duplicates()
        conflicts = distinct_rows[distinct_rows.duplicated(subset=key_columns, keep=False)]
        report["conflicting_keys"] = sorted(
            "|".join(map(str, k)) for k in conflicts[key_columns].drop_duplicates().itertuples(index=False)
        )
    return report


SOURCE_KEYS = {"transactions": ["transaction_id"], "stores": ["store_id"], "products": ["product_id"]}


def profile_sources(as_of: date | None = None, output_dir: Path = OUTPUT_DIR) -> dict:
    """Profile every raw source and write output/profiling_report.json."""
    as_of = as_of or date.today()
    report = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "as_of": as_of.isoformat(),
        "sources": {s: profile(read_raw(s), s, SOURCE_KEYS[s], as_of) for s in SOURCES},
    }
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "profiling_report.json").write_text(json.dumps(report, indent=2))
    return report


if __name__ == "__main__":
    result = profile_sources()
    for src, rpt in result["sources"].items():
        print(f"{src}: {rpt['row_count']} rows, {rpt['duplicate_row_count']} exact dupes, "
              f"{rpt.get('duplicate_key_count', 0)} duplicate keys")
