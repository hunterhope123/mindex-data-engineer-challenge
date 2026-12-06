"""
Analytics tests: load a small hand-built star schema into SQLite and check every
query against answers worked out by hand. The fixture is built directly, not
through the cleaner, so these tests check the SQL on its own.

Fixture (net_amount):
    T1 2026-05-31 S1 P1(A) C1     200
    T2 2026-05-02 S2 P1(A) C2     150
    T3 2026-05-10 S2 P2(B) C2     -50  return
    T4 2026-04-30 S3 P2(B) C1     999  outside the 30-day window
    T5 2026-05-20 S1 P2(B) guest  300
    T6 2026-04-01 S1 P1(A) C3     100  outside the 30-day window
"""

import sqlite3
from datetime import date

import pandas as pd
import pytest

from analytics import run_query
from loader import DDL, _insert, build_dim_date


@pytest.fixture()
def conn():
    con = sqlite3.connect(":memory:")
    con.executescript(DDL)
    _insert(con, "dim_date", build_dim_date(pd.Series([date(2026, 4, 1), date(2026, 5, 31)])))
    _insert(con, "dim_store", pd.DataFrame({
        "store_key": [1, 2, 3], "store_id": ["S1", "S2", "S3"], "store_name": ["One", "Two", "Three"],
        "city": None, "state": None, "zip_code": None,
        "region": ["Northeast", "West", "South"], "opened_date": None,
        "region_is_derived": 0, "zip_is_valid": 1}))
    _insert(con, "dim_product", pd.DataFrame({
        "product_key": [1, 2], "product_id": ["P1", "P2"], "product_name": ["p1", "p2"],
        "category": ["A", "B"], "supplier_id": None, "list_price": [100.0, 999.0],
        "list_price_source": "catalog", "category_is_missing": 0}))
    rows = [  # id, date, store_key, product_key, customer, qty, net
        ("T1", 20260531, 1, 1, "C1", 2, 200.0),
        ("T2", 20260502, 2, 1, "C2", 1, 150.0),
        ("T3", 20260510, 2, 2, "C2", -1, -50.0),
        ("T4", 20260430, 3, 2, "C1", 1, 999.0),
        ("T5", 20260520, 1, 2, None, 1, 300.0),
        ("T6", 20260401, 1, 1, "C3", 1, 100.0),
    ]
    fact = pd.DataFrame(rows, columns=["transaction_id", "date_key", "store_key", "product_key",
                                       "customer_id", "quantity", "net_amount"])
    fact["unit_price"] = (fact["net_amount"] / fact["quantity"]).abs()
    fact["gross_amount"] = fact["net_amount"]
    fact["discount_amount"] = 0.0
    fact["is_return"] = (fact["quantity"] < 0).astype(int)
    fact["is_guest"] = fact["customer_id"].isna().astype(int)
    fact["is_discounted"] = 0
    _insert(con, "fact_sales", fact)
    yield con
    con.close()


def test_q1_window_ends_on_last_sale_and_returns_reduce_revenue(conn):
    rows = run_query(conn, "q1_top_5_stores_last_30_days")

    assert [(r["store_id"], r["net_revenue"]) for r in rows] == [("S1", 500.0), ("S2", 100.0)]
    assert (rows[0]["window_start"], rows[0]["window_end"]) == ("2026-05-02", "2026-05-31")
    # S3's only sale (Apr 30) is one day outside the window, so S3 is absent


def test_q2_month_over_month_by_category(conn):
    rows = {(r["category"], r["year_month"]): r for r in run_query(conn, "q2_mom_revenue_change_by_category")}

    assert rows[("A", "2026-04")]["mom_change_pct"] is None           # first month
    assert rows[("A", "2026-05")]["mom_change_pct"] == 250.0          # 100 -> 350
    assert rows[("B", "2026-05")]["mom_change_pct"] == pytest.approx(-74.97, abs=0.01)  # 999 -> 250
    assert rows[("B", "2026-05")]["is_complete_month"] == 1


def test_q3_return_rate_and_flag(conn):
    rows = {r["store_id"]: r for r in run_query(conn, "q3_return_rate_by_store")}

    assert (rows["S2"]["return_transactions"], rows["S2"]["total_transactions"]) == (1, 2)
    assert rows["S2"]["return_rate_pct"] == 50.0 and rows["S2"]["is_flagged"] == 1
    assert rows["S1"]["return_rate_pct"] == 0.0 and rows["S1"]["is_flagged"] == 0


def test_q4_average_excludes_returns_but_includes_guests(conn):
    rows = {r["region"]: r for r in run_query(conn, "q4_avg_transaction_value_by_region")}

    assert rows["Northeast"]["avg_transaction_value"] == 200.0   # (200 + 300 guest + 100) / 3
    assert rows["West"]["avg_transaction_value"] == 150.0        # the -50 return is excluded
    assert rows["South"]["avg_transaction_value"] == 999.0


def test_q5_customers_exclude_guests_and_net_returns(conn):
    rows = run_query(conn, "q5_top_10_customers_lifetime_spend")

    assert [r["customer_id"] for r in rows] == ["C1", "C2", "C3"]   # guest absent; C2/C3 tie -> by id
    c1, c2 = rows[0], rows[1]
    assert (c1["lifetime_spend"], c1["transaction_count"], c1["avg_order_value"]) == (1199.0, 2, 599.5)
    assert (c2["lifetime_spend"], c2["transaction_count"], c2["avg_order_value"]) == (100.0, 1, 150.0)
    assert (c2["return_count"], c2["returned_amount"]) == (1, 50.0)


def test_q2_month_without_sales_shows_zero_not_missing():
    con = sqlite3.connect(":memory:")
    con.executescript(DDL)
    _insert(con, "dim_date", build_dim_date(pd.Series([date(2026, 4, 1), date(2026, 5, 31)])))
    _insert(con, "dim_store", pd.DataFrame({
        "store_key": [1], "store_id": ["S1"], "store_name": ["One"], "city": None, "state": None,
        "zip_code": None, "region": ["West"], "opened_date": None, "region_is_derived": 0, "zip_is_valid": 1}))
    _insert(con, "dim_product", pd.DataFrame({
        "product_key": [1], "product_id": ["P1"], "product_name": ["p1"], "category": ["A"],
        "supplier_id": None, "list_price": [10.0], "list_price_source": "catalog", "category_is_missing": 0}))
    _insert(con, "fact_sales", pd.DataFrame([{
        "transaction_id": "T1", "date_key": 20260410, "store_key": 1, "product_key": 1, "customer_id": "C1",
        "quantity": 1, "unit_price": 10.0, "gross_amount": 10.0, "discount_amount": 0.0, "net_amount": 10.0,
        "is_return": 0, "is_guest": 0, "is_discounted": 0}]))

    may = [r for r in run_query(con, "q2_mom_revenue_change_by_category") if r["year_month"] == "2026-05"]
    con.close()
    assert len(may) == 1 and may[0]["net_revenue"] == 0
    assert may[0]["mom_change_pct"] == -100.0
