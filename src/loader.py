"""
Part 3 — Load the warehouse (the "gold" step, plus the silver staging tables).

The warehouse is rebuilt from scratch on every run (full refresh). With ~500 rows
that is the simplest way to stay idempotent: running twice gives the same database.
The README covers how this would change to incremental loads at scale.

Tables
  Gold (star schema):  dim_date, dim_store, dim_product, fact_sales, product_catalog_price
  Silver (audit):      stg_transactions, stg_stores, stg_products,
                       rejected_transactions, data_quality_issues
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

import pandas as pd

from cleaner import CleanResult

DDL = """
CREATE TABLE dim_date (
    date_key        INTEGER PRIMARY KEY,      -- YYYYMMDD, readable and sorts correctly
    full_date       TEXT    NOT NULL UNIQUE,  -- ISO 8601
    year            INTEGER NOT NULL,
    quarter         INTEGER NOT NULL,
    month           INTEGER NOT NULL,
    month_name      TEXT    NOT NULL,
    year_month      TEXT    NOT NULL,         -- 'YYYY-MM', for month-level grouping
    week_of_year    INTEGER NOT NULL,         -- ISO week
    day_of_month    INTEGER NOT NULL,
    day_of_week     INTEGER NOT NULL,         -- 1 = Monday
    day_name        TEXT    NOT NULL,
    is_weekend      INTEGER NOT NULL
);

CREATE TABLE dim_store (
    store_key          INTEGER PRIMARY KEY,
    store_id           TEXT    NOT NULL UNIQUE,
    store_name         TEXT    NOT NULL,
    city               TEXT,
    state              TEXT,
    zip_code           TEXT,                 -- NULL when the source value was malformed
    region             TEXT    NOT NULL,
    opened_date        TEXT,
    region_is_derived  INTEGER NOT NULL,     -- 1 = filled in from state, not from source
    zip_is_valid       INTEGER NOT NULL
);

CREATE TABLE dim_product (
    product_key          INTEGER PRIMARY KEY,
    product_id           TEXT    NOT NULL UNIQUE,
    product_name         TEXT    NOT NULL,
    category             TEXT    NOT NULL,   -- 'Unknown' when the source was blank
    supplier_id          TEXT,
    list_price           REAL,               -- reference only; revenue uses the fact's price
    list_price_source    TEXT    NOT NULL,
    category_is_missing  INTEGER NOT NULL
);

-- Every distinct price the catalog has listed. No effective dates exist in the
-- source, so this is a record of what was listed, not a dated price history.
CREATE TABLE product_catalog_price (
    product_key    INTEGER NOT NULL REFERENCES dim_product(product_key),
    catalog_price  REAL    NOT NULL,
    PRIMARY KEY (product_key, catalog_price)
);

-- Grain: one row per transaction (sale or return).
CREATE TABLE fact_sales (
    transaction_id   TEXT    PRIMARY KEY,
    date_key         INTEGER NOT NULL REFERENCES dim_date(date_key),
    store_key        INTEGER NOT NULL REFERENCES dim_store(store_key),
    product_key      INTEGER NOT NULL REFERENCES dim_product(product_key),
    customer_id      TEXT,                  -- NULL = guest checkout
    quantity         INTEGER NOT NULL,      -- negative for returns
    unit_price       REAL    NOT NULL,      -- price actually charged on this sale
    gross_amount     REAL    NOT NULL,      -- quantity x unit_price
    discount_amount  REAL    NOT NULL,      -- gross_amount - net_amount
    net_amount       REAL    NOT NULL,      -- what was charged; negative for returns
    is_return        INTEGER NOT NULL,
    is_guest         INTEGER NOT NULL,
    is_discounted    INTEGER NOT NULL
);

CREATE INDEX ix_fact_sales_date    ON fact_sales(date_key);
CREATE INDEX ix_fact_sales_store   ON fact_sales(store_key);
CREATE INDEX ix_fact_sales_product ON fact_sales(product_key);
CREATE INDEX ix_fact_sales_customer ON fact_sales(customer_id);
"""


def build_dim_date(dates: pd.Series) -> pd.DataFrame:
    """One row for every calendar day between the first and last sale, gaps included."""
    days = pd.date_range(pd.to_datetime(dates).min(), pd.to_datetime(dates).max(), freq="D")
    iso = days.isocalendar()
    return pd.DataFrame({
        "date_key": days.strftime("%Y%m%d").astype(int),
        "full_date": days.strftime("%Y-%m-%d"),
        "year": days.year,
        "quarter": days.quarter,
        "month": days.month,
        "month_name": days.strftime("%B"),
        "year_month": days.strftime("%Y-%m"),
        "week_of_year": iso["week"].to_numpy(),
        "day_of_month": days.day,
        "day_of_week": days.day_of_week + 1,
        "day_name": days.strftime("%A"),
        "is_weekend": (days.day_of_week >= 5).astype(int),
    })


def _with_surrogate_key(df: pd.DataFrame, natural_key: str, key_name: str) -> pd.DataFrame:
    """Number rows 1..n in natural-key order so keys are the same on every run."""
    out = df.sort_values(natural_key).reset_index(drop=True)
    out.insert(0, key_name, range(1, len(out) + 1))
    return out


def build_star(clean: CleanResult) -> dict[str, pd.DataFrame]:
    dim_date = build_dim_date(clean.transactions["transaction_date"])

    dim_store = _with_surrogate_key(clean.stores, "store_id", "store_key")[[
        "store_key", "store_id", "store_name", "city", "state", "zip_code", "region",
        "opened_date", "region_is_derived", "zip_is_valid"]]

    dim_product = _with_surrogate_key(clean.products, "product_id", "product_key")[[
        "product_key", "product_id", "product_name", "category", "supplier_id",
        "list_price", "list_price_source", "category_is_missing"]]

    prices = clean.product_prices.merge(dim_product[["product_id", "product_key"]], on="product_id")
    product_catalog_price = prices[["product_key", "catalog_price"]]

    tx = clean.transactions
    fact = (tx
            .merge(dim_store[["store_id", "store_key"]], on="store_id", how="left")
            .merge(dim_product[["product_id", "product_key"]], on="product_id", how="left"))
    fact["date_key"] = pd.to_datetime(fact["transaction_date"]).dt.strftime("%Y%m%d").astype(int)
    fact["gross_amount"] = (fact["quantity"] * fact["unit_price"]).round(2)
    fact = fact.rename(columns={"total_amount": "net_amount"})[[
        "transaction_id", "date_key", "store_key", "product_key", "customer_id", "quantity",
        "unit_price", "gross_amount", "discount_amount", "net_amount",
        "is_return", "is_guest", "is_discounted"]]

    return {"dim_date": dim_date, "dim_store": dim_store, "dim_product": dim_product,
            "product_catalog_price": product_catalog_price, "fact_sales": fact}


def _insert(conn: sqlite3.Connection, table: str, df: pd.DataFrame) -> None:
    """Insert into a table created by DDL, so column types and constraints come from the schema."""
    cols = ", ".join(df.columns)
    marks = ", ".join("?" * len(df.columns))
    rows = df.astype(object).where(df.notna(), None)
    def to_sql_value(v):
        if isinstance(v, bool):
            return int(v)
        if hasattr(v, "isoformat"):  # dates are stored as ISO text
            return v.isoformat()
        return v
    rows = [tuple(map(to_sql_value, r)) for r in rows.itertuples(index=False)]
    conn.executemany(f"INSERT INTO {table} ({cols}) VALUES ({marks})", rows)


def _stage(df: pd.DataFrame) -> pd.DataFrame:
    """Staging tables keep everything; dates and flags become SQLite-friendly text/ints."""
    out = df.copy()
    for c in out.columns:
        if out[c].dtype == bool:
            out[c] = out[c].astype(int)
        elif out[c].dtype == object or str(out[c].dtype).startswith(("string", "datetime")):
            out[c] = out[c].astype("string")
    return out


def validate_warehouse(conn: sqlite3.Connection, clean: CleanResult) -> dict:
    """Post-load checks. Any failure stops the pipeline: a wrong warehouse is worse than none."""
    q = lambda sql: conn.execute(sql).fetchone()[0]  # noqa: E731
    checks = {
        "fact_row_count_matches_clean": q("SELECT COUNT(*) FROM fact_sales") == len(clean.transactions),
        "net_amount_reconciles_to_clean": round(q("SELECT SUM(net_amount) FROM fact_sales"), 2)
            == round(float(clean.transactions["total_amount"].sum()), 2),
        "no_orphan_dates": q("SELECT COUNT(*) FROM fact_sales f LEFT JOIN dim_date d "
                             "USING (date_key) WHERE d.date_key IS NULL") == 0,
        "no_orphan_stores": q("SELECT COUNT(*) FROM fact_sales f LEFT JOIN dim_store s "
                              "USING (store_key) WHERE s.store_key IS NULL") == 0,
        "no_orphan_products": q("SELECT COUNT(*) FROM fact_sales f LEFT JOIN dim_product p "
                                "USING (product_key) WHERE p.product_key IS NULL") == 0,
        "dim_date_has_no_gaps": q("SELECT COUNT(*) FROM dim_date")
            == q("SELECT CAST(julianday(MAX(full_date)) - julianday(MIN(full_date)) + 1 AS INT) FROM dim_date"),
        "raw_rows_reconcile": q("SELECT COUNT(*) FROM stg_transactions")
            + q("SELECT COUNT(*) FROM rejected_transactions")
            == len(clean.transactions) + len(clean.rejected_transactions),
    }
    failed = [k for k, ok in checks.items() if not ok]
    if failed:
        raise AssertionError(f"Warehouse validation failed: {failed}")
    return checks


def load_warehouse(clean: CleanResult, db_path: Path) -> dict:
    """Rebuild the warehouse at db_path. Returns the validation results."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    if db_path.exists():
        db_path.unlink()

    star = build_star(clean)
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.executescript(DDL)
        for table in ["dim_date", "dim_store", "dim_product", "product_catalog_price", "fact_sales"]:
            _insert(conn, table, star[table])

        # Silver / audit tables: written as-is, schema follows the DataFrame.
        _stage(clean.transactions).to_sql("stg_transactions", conn, index=False)
        _stage(clean.stores).to_sql("stg_stores", conn, index=False)
        _stage(clean.products).to_sql("stg_products", conn, index=False)
        _stage(clean.rejected_transactions).to_sql("rejected_transactions", conn, index=False)
        pd.DataFrame(clean.issues).to_sql("data_quality_issues", conn, index=False)

        results = validate_warehouse(conn, clean)
    return results
