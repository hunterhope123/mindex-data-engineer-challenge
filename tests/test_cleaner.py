"""Tests for cleaning rules. Each one builds a tiny input with a known right answer."""

from datetime import date

import pandas as pd
import pytest

from cleaner import (IssueLog, clean_all, clean_products, clean_stores, is_valid_zip,
                     parse_amount, parse_mixed_dates)


def _stores():
    return pd.DataFrame({
        "store_id": ["S1", "S2", "S2", "S3"],
        "store_name": ["North", "Downtown", "Downtown Ctr", "Lloyd"],
        "city": ["Victor", "Rochester", "Rochester", "Portland"],
        "state": ["NY", "NY", "NY", "OR"],
        "zip_code": pd.Series(["14564", "14604", "14604", "0938"], dtype="string"),
        "region": ["Northeast", "Northeast", "Northeast", None],
        "opened_date": ["2010-01-01"] * 4,
    })


def _products():
    return pd.DataFrame({
        "product_id": ["P1", "P2", "P2", "P3", "P3"],
        "product_name": ["A", "B", "B", "C", "C"],
        "category": ["Apparel", None, None, "Apparel", "Apparel"],
        "unit_price": [10.0, 0.0, 0.0, 20.0, 25.0],
        "supplier_id": ["SUP1", "SUP2", "SUP2", "SUP1", "SUP1"],
    })


def _transactions():
    rows = [
        # id,    date,          store, product, customer, qty, price, total
        ("T1", "2026-05-01",  "S1", "P1", "C1",  2, 10.0, "20.00"),
        ("T2", "05/02/2026",  "S1", "P1", "C1",  1, 10.0, "$10.00"),
        ("T3", "03-05-2026",  "S2", "P3", None,  1, 20.0, "18.00"),   # guest + discount
        ("T4", "2026-05-04",  "S1", "P1", "C2", -1, 10.0, "-10.00"),  # return
        ("T1", "2026-05-01",  "S1", "P1", "C1",  2, 10.0, "20.00"),   # exact duplicate of T1
        ("T5", "2026-05-05",  "S9", "P1", "C1",  1, 10.0, "10.00"),   # unknown store
        ("T6", "2026-05-05",  "S1", "P9", "C1",  1, 10.0, "10.00"),   # unknown product
        ("T7", "2026-05-05",  "S1", "P1", "C1",  0, 10.0, "0"),       # zero quantity
        ("T8", "2026-07-01",  "S1", "P1", "C1",  1, 10.0, "10.00"),   # after extract date
    ]
    cols = ["transaction_id", "transaction_date", "store_id", "product_id", "customer_id",
            "quantity", "unit_price", "total_amount"]
    df = pd.DataFrame(rows, columns=cols)
    for c in ["transaction_id", "transaction_date", "store_id", "product_id", "customer_id"]:
        df[c] = df[c].astype("string")
    return df


# ── Value-level transformations ──────────────────────────────────────────────

def test_mixed_date_formats_resolve_to_the_same_calendar_dates():
    parsed = parse_mixed_dates(pd.Series(["2026-05-03", "05/03/2026", "03-05-2026", "3rd May"]))
    assert list(parsed[:3].dt.date) == [date(2026, 5, 3)] * 3  # US slash vs EU dash, same day
    assert pd.isna(parsed[3])                                   # unknown shape is not guessed


def test_currency_strings_become_numbers():
    out = parse_amount(pd.Series(["$1,234.50", "-152.96", "305.92", "abc"]))
    assert out[:3].tolist() == [1234.5, -152.96, 305.92]
    assert pd.isna(out[3])


def test_zip_validation_rejects_short_codes():
    assert is_valid_zip(pd.Series(["14564", "0938", "1456A", None])).tolist() == [True, False, False, False]


# ── Table-level rules ────────────────────────────────────────────────────────

def test_stores_dedupe_derive_region_and_null_bad_zip():
    log = IssueLog()
    out = clean_stores(_stores(), log).set_index("store_id")

    assert len(out) == 3
    assert out.loc["S2", "store_name"] == "Downtown"       # first row wins
    assert out.loc["S3", "region"] == "West"                # OR -> West via Census map
    assert bool(out.loc["S3", "region_is_derived"]) is True
    assert pd.isna(out.loc["S3", "zip_code"])
    assert out.loc["S3", "zip_code_raw"] == "0938"          # raw kept for audit
    assert {e["issue"] for e in log.entries} >= {"NULL region", "Malformed zip code (not 5 digits)"}


def test_products_resolve_zero_and_conflicting_prices_from_sales():
    tx = pd.DataFrame({"product_id": ["P2", "P2", "P3", "P3", "P3"],
                       "unit_price": [55.0, 55.0, 20.0, 20.0, 25.0]})
    dim, prices = clean_products(_products(), tx, IssueLog())
    dim = dim.set_index("product_id")

    assert len(dim) == 3                                          # one row per product
    assert dim.loc["P2", "list_price"] == 55.0                    # $0 catalog -> observed price
    assert dim.loc["P2", "list_price_source"] == "observed_in_sales"
    assert dim.loc["P2", "category"] == "Unknown"
    assert dim.loc["P3", "list_price"] == 20.0                    # conflict -> price actually sold
    assert sorted(prices.query("product_id == 'P3'")["catalog_price"]) == [20.0, 25.0]
    assert 0.0 not in prices["catalog_price"].tolist()            # placeholder not kept as a price


def test_transactions_every_row_is_kept_or_rejected_with_reason():
    tx = _transactions()
    result = clean_all(tx, _stores(), _products(), extract_date=date(2026, 6, 2))
    clean = result.transactions.set_index("transaction_id")
    rejected = result.rejected_transactions

    assert len(clean) + len(rejected) == len(tx)
    assert set(clean.index) == {"T1", "T2", "T3", "T4"}
    assert dict(zip(rejected["transaction_id"], rejected["reject_reason"])) == {
        "T1": "exact_duplicate",
        "T5": "unknown_store",
        "T6": "unknown_product",
        "T7": "zero_quantity",
        "T8": "future_date",
    }
    assert clean.loc["T2", "total_amount"] == 10.0
    assert clean.loc["T2", "transaction_date"] == date(2026, 5, 2)
    assert bool(clean.loc["T4", "is_return"]) is True


def test_discount_and_guest_flags():
    result = clean_all(_transactions(), _stores(), _products(), extract_date=date(2026, 6, 2))
    t3 = result.transactions.set_index("transaction_id").loc["T3"]

    assert bool(t3["is_guest"]) is True
    assert bool(t3["is_discounted"]) is True
    assert t3["discount_amount"] == pytest.approx(2.0)   # 1 x 20.00 expected, 18.00 charged
    assert t3["total_amount"] == 18.0                     # revenue = what was charged
