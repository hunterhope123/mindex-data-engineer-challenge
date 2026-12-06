"""Small hand-built source frames shared by the test modules. Every value is chosen so the expected result is known."""

import pandas as pd


def make_stores():
    return pd.DataFrame({
        "store_id": ["S1", "S2", "S2", "S3"],
        "store_name": ["North", "Downtown", "Downtown Ctr", "Lloyd"],
        "city": ["Victor", "Rochester", "Rochester", "Portland"],
        "state": ["NY", "NY", "NY", "OR"],
        "zip_code": pd.Series(["14564", "14604", "14604", "0938"], dtype="string"),
        "region": ["Northeast", "Northeast", "Northeast", None],
        "opened_date": ["2010-01-01"] * 4,
    })


def make_products():
    return pd.DataFrame({
        "product_id": ["P1", "P2", "P2", "P3", "P3"],
        "product_name": ["A", "B", "B", "C", "C"],
        "category": ["Apparel", None, None, "Apparel", "Apparel"],
        "unit_price": [10.0, 0.0, 0.0, 20.0, 25.0],
        "supplier_id": ["SUP1", "SUP2", "SUP2", "SUP1", "SUP1"],
    })


def make_transactions():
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
