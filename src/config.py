"""Central paths and source-read settings shared by every pipeline stage."""

from pathlib import Path

import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parent.parent
RAW_DIR = PROJECT_ROOT / "data" / "raw"
OUTPUT_DIR = PROJECT_ROOT / "output"

SOURCES = ("transactions", "stores", "products")

# Read identifiers and codes as text so nothing is silently coerced on the way in
# (e.g. zip "0938" would become the integer 938 under default inference).
# Measures are left to pandas inference on purpose: if a measure column comes back
# as text, that is itself a data quality signal the profiler should surface.
RAW_DTYPES: dict[str, dict[str, str]] = {
    "transactions": {"transaction_id": "string", "store_id": "string",
                     "product_id": "string", "customer_id": "string",
                     "transaction_date": "string"},
    "stores": {"store_id": "string", "zip_code": "string", "opened_date": "string"},
    "products": {"product_id": "string", "supplier_id": "string"},
}


def read_raw(name: str, raw_dir: Path = RAW_DIR) -> pd.DataFrame:
    """Read one source file exactly as exported. Raw files are never modified."""
    return pd.read_csv(raw_dir / f"{name}.csv", dtype=RAW_DTYPES.get(name))
