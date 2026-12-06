"""Tests for the warehouse load: schema, keys and reconciliation on a tiny known input."""

import sqlite3
from contextlib import closing
from datetime import date

import pandas as pd

from cleaner import clean_all
from loader import build_dim_date, load_warehouse
from sample_data import make_products, make_stores, make_transactions


def test_dim_date_covers_every_day_including_days_without_sales():
    dim = build_dim_date(pd.Series([date(2026, 2, 27), date(2026, 3, 2)]))

    assert dim["full_date"].tolist() == ["2026-02-27", "2026-02-28", "2026-03-01", "2026-03-02"]
    assert dim["date_key"].tolist()[0] == 20260227
    sat = dim.set_index("full_date").loc["2026-02-28"]
    assert (sat["day_name"], sat["is_weekend"], sat["day_of_week"]) == ("Saturday", 1, 6)


def test_load_builds_star_that_reconciles_to_clean_data(tmp_path):
    clean = clean_all(make_transactions(), make_stores(), make_products(), extract_date=date(2026, 6, 2))
    checks = load_warehouse(clean, tmp_path / "wh.db")
    assert all(checks.values())

    with closing(sqlite3.connect(tmp_path / "wh.db")) as conn, conn:
        fact = pd.read_sql("SELECT * FROM fact_sales ORDER BY transaction_id", conn)
        rejected = pd.read_sql("SELECT transaction_id, reject_reason FROM rejected_transactions", conn)
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []

    assert fact["transaction_id"].tolist() == ["T1", "T2", "T3", "T4"]
    assert fact["net_amount"].sum() == 20 + 10 + 18 - 10          # return nets off
    t3 = fact.set_index("transaction_id").loc["T3"]
    assert (t3["gross_amount"], t3["discount_amount"], t3["net_amount"]) == (20.0, 2.0, 18.0)
    assert len(rejected) == 5


def test_reload_is_idempotent(tmp_path):
    clean = clean_all(make_transactions(), make_stores(), make_products(), extract_date=date(2026, 6, 2))
    db = tmp_path / "wh.db"
    load_warehouse(clean, db)
    load_warehouse(clean, db)
    with closing(sqlite3.connect(db)) as conn, conn:
        assert conn.execute("SELECT COUNT(*) FROM fact_sales").fetchone()[0] == 4
