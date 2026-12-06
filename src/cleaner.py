"""
Part 2 — Cleaning (the "silver" step).

Every rule here comes from a finding in the profiling report. Each rule either
fixes a value, flags a row or rejects a row, and logs what it did to an issues
log, with a count, so the README table is backed by numbers the code produced.

Transactions are never silently dropped. Every raw row ends up either in the
clean output or in the rejects output with a reason, and `clean_all` checks
that the two add up to the raw row count.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date

import numpy as np
import pandas as pd

# The data was extracted on 2026-06-02 (the day after the last normal business
# date). Dates are judged against the extract date, not the day the pipeline
# runs; otherwise a rerun next year would accept rows that were impossible
# when the file was cut.
EXTRACT_DATE = date(2026, 6, 2)

# U.S. Census Bureau regions. The four region names in stores.csv match these exactly,
# and every store that has a region agrees with this map.
CENSUS_REGION = {
    **dict.fromkeys(["CT", "ME", "MA", "NH", "RI", "VT", "NJ", "NY", "PA"], "Northeast"),
    **dict.fromkeys(["IL", "IN", "MI", "OH", "WI", "IA", "KS", "MN", "MO", "NE", "ND", "SD"], "Midwest"),
    **dict.fromkeys(["DE", "DC", "FL", "GA", "MD", "NC", "SC", "VA", "WV", "AL", "KY", "MS",
                     "TN", "AR", "LA", "OK", "TX"], "South"),
    **dict.fromkeys(["AZ", "CO", "ID", "MT", "NV", "NM", "UT", "WY", "AK", "CA", "HI", "OR",
                     "WA"], "West"),
}

AMOUNT_TOLERANCE = 0.01  # a cent of rounding is not a discount


@dataclass
class IssueLog:
    """Collects one record per data quality rule that fired."""
    entries: list[dict] = field(default_factory=list)

    def add(self, issue: str, file: str, count: int, action: str) -> None:
        if count:
            self.entries.append({"issue": issue, "file": file, "count": int(count), "action": action})


@dataclass
class CleanResult:
    transactions: pd.DataFrame
    stores: pd.DataFrame
    products: pd.DataFrame
    product_prices: pd.DataFrame
    rejected_transactions: pd.DataFrame
    issues: list[dict]


# ── Value-level helpers (pure functions, unit tested) ────────────────────────

def parse_mixed_dates(values: pd.Series) -> pd.Series:
    """
    Parse the three date shapes found in the source.

    The separator tells the formats apart, so no value is ambiguous:
      YYYY-MM-DD  ISO
      MM/DD/YYYY  slashes, U.S. order
      DD-MM-YYYY  dashes with the year last, European order
    Anything else becomes NaT and is rejected downstream, not guessed.
    """
    s = values.astype("string").str.strip()
    out = pd.Series(pd.NaT, index=s.index, dtype="datetime64[ns]")
    patterns = [
        (r"^\d{4}-\d{2}-\d{2}$", "%Y-%m-%d"),
        (r"^\d{2}/\d{2}/\d{4}$", "%m/%d/%Y"),
        (r"^\d{2}-\d{2}-\d{4}$", "%d-%m-%Y"),
    ]
    for pattern, fmt in patterns:
        mask = s.str.match(pattern).fillna(False).astype(bool)
        out[mask] = pd.to_datetime(s[mask], format=fmt, errors="coerce")
    return out


def parse_amount(values: pd.Series) -> pd.Series:
    """'$1,234.50' -> 1234.5. Values that still aren't numbers become NaN."""
    cleaned = values.astype("string").str.replace(r"[$,\s]", "", regex=True)
    return pd.to_numeric(cleaned, errors="coerce").astype("float64")


def is_valid_zip(values: pd.Series) -> pd.Series:
    return values.astype("string").str.fullmatch(r"\d{5}").fillna(False).astype(bool)


def _strip_text(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()
    for c in df.columns:
        if pd.api.types.is_string_dtype(df[c]) or df[c].dtype == object:
            df[c] = df[c].astype("string").str.strip().replace("", pd.NA)
    return df


# ── Stores ───────────────────────────────────────────────────────────────────

def clean_stores(raw: pd.DataFrame, log: IssueLog) -> pd.DataFrame:
    df = _strip_text(raw)

    # Same store_id with different names: keep the first row the source gives.
    # Everything except the name agrees, so the choice changes no analytics.
    dupes = df[df.duplicated("store_id", keep=False)]
    for sid, grp in dupes.groupby("store_id"):
        kept, dropped = grp.iloc[0]["store_name"], list(grp.iloc[1:]["store_name"])
        log.add(f"Duplicate store_id {sid} with different names "
                f"('{kept}' kept; {dropped} dropped)", "stores.csv", len(grp) - 1,
                "Kept first row, logged the alternate name")
    df = df.drop_duplicates("store_id", keep="first").copy()

    # Missing region: fill in from the state using the Census map the source already follows.
    missing = df["region"].isna()
    df["region_is_derived"] = missing
    df.loc[missing, "region"] = df.loc[missing, "state"].map(CENSUS_REGION)
    log.add("NULL region", "stores.csv", missing.sum(),
            "Derived from state via Census region map; region_is_derived flag")
    still_missing = df["region"].isna()
    df.loc[still_missing, "region"] = "Unknown"
    log.add("NULL region with unmapped state", "stores.csv", still_missing.sum(), "Set to 'Unknown'")

    conflicts = (~missing) & df["state"].map(CENSUS_REGION).notna() & (
        df["region"] != df["state"].map(CENSUS_REGION))
    log.add("Region disagrees with state's Census region", "stores.csv", conflicts.sum(),
            "Kept source value, flagged for review")

    # Malformed zip: don't guess the missing digit. Keep the raw value for audit.
    df["zip_code_raw"] = df["zip_code"]
    bad_zip = ~is_valid_zip(df["zip_code"])
    df["zip_is_valid"] = ~bad_zip
    df.loc[bad_zip, "zip_code"] = pd.NA
    log.add("Malformed zip code (not 5 digits)", "stores.csv", bad_zip.sum(),
            "zip_code set to NULL, raw value kept, zip_is_valid flag")

    df["opened_date"] = parse_mixed_dates(df["opened_date"]).dt.date
    return df.reset_index(drop=True)


# ── Products ─────────────────────────────────────────────────────────────────

def clean_products(raw: pd.DataFrame, raw_tx: pd.DataFrame, log: IssueLog
                   ) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Return (one row per product, every distinct catalog price on record)."""
    df = _strip_text(raw)

    exact = df.duplicated()
    log.add("Exact duplicate product row", "products.csv", exact.sum(), "Dropped (keep one)")
    df = df[~exact].copy()

    missing_cat = df["category"].isna()
    log.add("NULL category", "products.csv", df.loc[missing_cat, "product_id"].nunique(),
            "Set to 'Unknown'; category_is_missing flag")
    df["category_is_missing"] = missing_cat
    df["category"] = df["category"].fillna("Unknown")

    zero_price = df["unit_price"] <= 0
    log.add("Zero or negative catalog price", "products.csv", zero_price.sum(),
            "Treated as missing; list price taken from actual sales")

    # Every price the catalog has ever listed (the $0 placeholder excluded), kept for audit.
    prices = (df.loc[~zero_price, ["product_id", "unit_price"]]
              .drop_duplicates().rename(columns={"unit_price": "catalog_price"}))

    # What each product actually sold for: the price the store charged most often.
    tx_price = (raw_tx.groupby("product_id")["unit_price"]
                .agg(lambda s: s.mode().iloc[0]).rename("observed_price"))

    conflicting = prices["product_id"].value_counts()
    conflicting = set(conflicting[conflicting > 1].index)
    log.add("Product with more than one catalog price", "products.csv", len(conflicting),
            "One dim row; list price = catalog price matching actual sales; all prices kept "
            "in product_catalog_price")

    def resolve(pid: str) -> tuple[float | None, str]:
        candidates = prices.loc[prices["product_id"] == pid, "catalog_price"].tolist()
        observed = tx_price.get(pid)
        if len(candidates) == 1:
            return candidates[0], "catalog"
        if len(candidates) > 1:
            if observed is not None and any(abs(c - observed) < AMOUNT_TOLERANCE for c in candidates):
                return observed, "catalog_conflict_resolved_by_sales"
            return None, "catalog_conflict_unresolved"
        if observed is not None:
            return float(observed), "observed_in_sales"
        return None, "unknown"

    dim = df.drop_duplicates("product_id").drop(columns="unit_price").copy()
    resolved = dim["product_id"].map(resolve)
    dim["list_price"] = resolved.map(lambda r: r[0])
    dim["list_price_source"] = resolved.map(lambda r: r[1])
    dim["category_is_missing"] = dim["product_id"].isin(df.loc[missing_cat, "product_id"])
    return dim.reset_index(drop=True), prices.reset_index(drop=True)


# ── Transactions ─────────────────────────────────────────────────────────────

def clean_transactions(raw: pd.DataFrame, stores: pd.DataFrame, products: pd.DataFrame,
                       log: IssueLog, extract_date: date = EXTRACT_DATE
                       ) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Return (clean rows, rejected rows with a reject_reason)."""
    df = _strip_text(raw)
    df["source_row_number"] = np.arange(2, len(df) + 2)  # line in the CSV, header = 1

    # 1. Standardise types
    df["transaction_date_raw"] = df["transaction_date"]
    df["transaction_date"] = parse_mixed_dates(df["transaction_date"])
    non_iso = ~df["transaction_date_raw"].str.match(r"^\d{4}-\d{2}-\d{2}$").fillna(False).astype(bool)
    log.add("Non-ISO date format (MM/DD/YYYY or DD-MM-YYYY)", "transactions.csv",
            (non_iso & df["transaction_date"].notna()).sum(),
            "Parsed by separator; raw value kept")

    df["total_amount_raw"] = df["total_amount"].astype("string")
    df["total_amount"] = parse_amount(df["total_amount"])
    log.add("total_amount stored as text with '$'", "transactions.csv",
            df["total_amount_raw"].str.contains(r"\$", regex=True).fillna(False).sum(),
            "Stripped '$' and ',' and cast to number")

    # 2. Rules that reject a row. A row can fail several; all reasons are recorded.
    rules: dict[str, pd.Series] = {}
    rules["exact_duplicate"] = df.drop(columns="source_row_number").duplicated(keep="first")
    first_ids = ~rules["exact_duplicate"]
    rules["conflicting_duplicate_id"] = (
        first_ids & df[first_ids].duplicated("transaction_id", keep=False).reindex(df.index, fill_value=False))
    rules["unparseable_date"] = df["transaction_date"].isna()
    rules["future_date"] = df["transaction_date"].dt.date > extract_date
    rules["unparseable_amount"] = df["total_amount"].isna()
    rules["zero_quantity"] = df["quantity"] == 0
    rules["quantity_amount_sign_mismatch"] = (
        np.sign(df["quantity"]) * np.sign(df["total_amount"].fillna(0)) < 0)
    rules["unknown_store"] = ~df["store_id"].isin(stores["store_id"])
    rules["unknown_product"] = ~df["product_id"].isin(products["product_id"])

    actions = {
        "exact_duplicate": "Rejected (kept first copy)",
        "conflicting_duplicate_id": "Rejected all copies; needs source fix",
        "unparseable_date": "Rejected",
        "future_date": f"Rejected (after extract date {extract_date})",
        "unparseable_amount": "Rejected",
        "zero_quantity": "Rejected (no sales value)",
        "quantity_amount_sign_mismatch": "Rejected",
        "unknown_store": "Rejected to rejects table (revenue held, not lost)",
        "unknown_product": "Rejected to rejects table (revenue held, not lost)",
    }
    for name, mask in rules.items():
        log.add(name.replace("_", " ").capitalize(), "transactions.csv", mask.sum(), actions[name])

    failed = pd.DataFrame(rules)
    df["reject_reason"] = failed.apply(lambda r: ";".join(failed.columns[r.values]), axis=1)
    is_rejected = df["reject_reason"] != ""

    rejected = df[is_rejected].copy()
    clean = df[~is_rejected].drop(columns="reject_reason").copy()

    # 3. Flags on rows we keep
    clean["is_return"] = clean["quantity"] < 0
    clean["is_guest"] = clean["customer_id"].isna()
    expected = (clean["quantity"] * clean["unit_price"]).round(2)
    clean["discount_amount"] = (expected - clean["total_amount"]).round(2)
    clean["is_discounted"] = clean["discount_amount"].abs() > AMOUNT_TOLERANCE
    log.add("Return transaction (negative quantity and amount)", "transactions.csv",
            clean["is_return"].sum(), "Kept; is_return flag; reduces net revenue")
    log.add("NULL customer_id (guest checkout)", "transactions.csv", clean["is_guest"].sum(),
            "Kept; is_guest flag; excluded only from customer analytics")
    log.add("total_amount != quantity x unit_price", "transactions.csv", clean["is_discounted"].sum(),
            "Kept; total_amount treated as what was charged; is_discounted flag")

    list_price = clean["product_id"].map(products.set_index("product_id")["list_price"])
    off_list = (clean["unit_price"] - list_price).abs() > AMOUNT_TOLERANCE
    log.add("Sale unit_price differs from resolved list price", "transactions.csv", off_list.sum(),
            "Kept; fact uses price actually charged")

    clean["transaction_date"] = clean["transaction_date"].dt.date
    rejected["transaction_date"] = rejected["transaction_date"].dt.date
    return clean.reset_index(drop=True), rejected.reset_index(drop=True)


# ── Orchestration ────────────────────────────────────────────────────────────

def clean_all(raw_transactions: pd.DataFrame, raw_stores: pd.DataFrame, raw_products: pd.DataFrame,
              extract_date: date = EXTRACT_DATE) -> CleanResult:
    log = IssueLog()
    stores = clean_stores(raw_stores, log)
    products, prices = clean_products(raw_products, raw_transactions, log)
    tx, rejected = clean_transactions(raw_transactions, stores, products, log, extract_date)

    # Reconciliation: every raw transaction is accounted for exactly once.
    if len(tx) + len(rejected) != len(raw_transactions):
        raise ValueError(f"Row reconciliation failed: {len(tx)} clean + {len(rejected)} rejected "
                         f"!= {len(raw_transactions)} raw")
    return CleanResult(tx, stores, products, prices, rejected, log.entries)


if __name__ == "__main__":
    from config import read_raw

    result = clean_all(read_raw("transactions"), read_raw("stores"), read_raw("products"))
    for e in result.issues:
        print(f"{e['count']:>4}  {e['file']:<17} {e['issue']}")
    print(f"\nclean={len(result.transactions)} rejected={len(result.rejected_transactions)}")
