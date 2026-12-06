"""
End-to-end pipeline: profile -> clean -> load -> analytics.

    python src/pipeline.py
    python src/pipeline.py --extract-date 2026-06-02
"""

from __future__ import annotations

import argparse
import json
import logging
from datetime import date

from analytics import run_analytics
from cleaner import EXTRACT_DATE, clean_all
from config import OUTPUT_DIR, read_raw
from loader import load_warehouse
from profiler import profile_sources

log = logging.getLogger("pipeline")


def run(extract_date: date = EXTRACT_DATE) -> None:
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    log.info("1/4 Profiling raw sources (future dates judged against %s)", extract_date)
    profile_sources(as_of=extract_date)

    log.info("2/4 Cleaning")
    clean = clean_all(read_raw("transactions"), read_raw("stores"), read_raw("products"), extract_date)
    (OUTPUT_DIR / "data_quality_log.json").write_text(json.dumps(clean.issues, indent=2))
    log.info("    %d clean transactions, %d rejected, %d issue types logged",
             len(clean.transactions), len(clean.rejected_transactions), len(clean.issues))

    log.info("3/4 Loading warehouse")
    checks = load_warehouse(clean, OUTPUT_DIR / "warehouse.db")
    log.info("    %d/%d validation checks passed", sum(checks.values()), len(checks))

    log.info("4/4 Running analytics")
    run_analytics(OUTPUT_DIR / "warehouse.db", OUTPUT_DIR / "analytics.json")

    log.info("Done. Outputs in %s", OUTPUT_DIR)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--extract-date", type=date.fromisoformat, default=EXTRACT_DATE,
                        help="date the source files were extracted (default: %(default)s)")
    run(parser.parse_args().extract_date)
