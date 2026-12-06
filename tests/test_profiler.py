"""Tests for the profiler. Each test feeds in a small frame whose answers are known in advance."""

import json
from datetime import date

import numpy as np
import pandas as pd

from profiler import profile

AS_OF = date(2026, 6, 2)


def test_empty_dataframe_does_not_crash_and_reports_zeros():
    df = pd.DataFrame({"amount": pd.Series([], dtype="float64"),
                       "label": pd.Series([], dtype="string")})
    rpt = profile(df, "empty", as_of=AS_OF)

    assert rpt["row_count"] == 0
    assert rpt["column_count"] == 2
    assert rpt["duplicate_row_count"] == 0
    assert rpt["columns"]["amount"]["null_pct"] == 0.0
    assert rpt["columns"]["amount"]["min"] is None
    json.dumps(rpt)  # must stay serialisable even when there is nothing to profile


def test_all_null_column_is_100_percent_null():
    df = pd.DataFrame({"id": ["a", "b", "c", "d"], "region": [None, None, None, None]})
    col = profile(df, "t", as_of=AS_OF)["columns"]["region"]

    assert col["null_count"] == 4
    assert col["null_pct"] == 100.0
    assert col["distinct_count"] == 0


def test_numeric_stats_count_zeros_and_negatives():
    df = pd.DataFrame({"qty": [3, 0, -2, 5, 0, np.nan]})
    col = profile(df, "t", as_of=AS_OF)["columns"]["qty"]

    assert col["kind"] == "numeric"
    assert (col["min"], col["max"]) == (-2, 5)
    assert col["mean"] == 1.2  # nulls excluded: (3+0-2+5+0)/5
    assert col["zero_count"] == 2
    assert col["negative_count"] == 1
    assert col["null_count"] == 1


def test_mixed_date_formats_are_parsed_and_future_dates_counted_against_as_of():
    df = pd.DataFrame({"transaction_date": ["2026-05-01", "05/20/2026", "25-05-2026",
                                            "2026-06-10", "not a date"]})
    col = profile(df, "t", as_of=AS_OF)["columns"]["transaction_date"]

    assert col["kind"] == "date"
    assert col["min_date"] == "2026-05-01"
    assert col["max_date"] == "2026-06-10"
    assert col["future_date_count"] == 1
    assert col["unparseable_count"] == 1
    assert set(col["top_value_shapes"]) == {"9999-99-99", "99/99/9999", "99-99-9999", "AAA A AAAA"}


def test_currency_text_in_amount_column_is_flagged_and_still_measured():
    df = pd.DataFrame({"total_amount": ["10.50", "$20.00", "-5", "$1,000.00"]})
    col = profile(df, "t", as_of=AS_OF)["columns"]["total_amount"]

    assert col["kind"] == "numeric_as_text"
    assert col["non_plain_numeric_count"] == 2
    assert col["max"] == 1000.0
    assert col["negative_count"] == 1


def test_exact_duplicates_vs_conflicting_keys():
    df = pd.DataFrame({
        "store_id":   ["S1", "S1", "S2", "S2", "S3"],
        "store_name": ["Mall", "Mall", "Downtown", "Downtown Ctr", "Plaza"],
    })
    rpt = profile(df, "stores", key_columns=["store_id"], as_of=AS_OF)

    assert rpt["duplicate_row_count"] == 1      # S1 is an exact copy
    assert rpt["duplicate_key_count"] == 2      # S1 and S2 both repeat
    assert rpt["conflicting_keys"] == ["S2"]    # only S2 disagrees with itself


def test_leading_zero_codes_are_kept_as_text_shapes():
    df = pd.DataFrame({"zip_code": pd.Series(["14564", "0938"], dtype="string")})
    col = profile(df, "t", as_of=AS_OF)["columns"]["zip_code"]

    assert col["kind"] == "text"
    assert col["top_value_shapes"] == {"99999": 1, "9999": 1}
