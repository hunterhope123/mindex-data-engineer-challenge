"""
Part 4 — Analytics.

Written in SQL against the star schema rather than in pandas:
  * it queries the warehouse that was just built, so it proves the model answers the questions;
  * it is plain, standard SQL (CTEs and window functions) that runs on any SQL warehouse;
  * analysts can read, review and reuse it without knowing Python.
Python only runs the queries and writes the results to JSON.

Every query reads from fact_sales and the dimensions only, never from staging or raw data.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path

RETURN_RATE_THRESHOLD = 0.10

QUESTIONS: dict[str, dict] = {
    "q1_top_5_stores_last_30_days": {
        "question": "Top 5 stores by net revenue in the most recent 30-day window of data",
        "assumptions": [
            "Window = the last 30 days that exist in the data (ending on the latest sale date), "
            "not 30 days back from the day the pipeline runs.",
            "Net revenue = sum of net_amount, so returns reduce revenue.",
        ],
        "sql": """
            WITH bounds AS (
                SELECT MAX(d.full_date)                  AS window_end,
                       DATE(MAX(d.full_date), '-29 days') AS window_start
                FROM fact_sales f JOIN dim_date d USING (date_key)
            )
            SELECT s.store_id,
                   s.store_name,
                   s.region,
                   ROUND(SUM(f.net_amount), 2)  AS net_revenue,
                   COUNT(*)                     AS transaction_count,
                   SUM(f.is_return)             AS return_count,
                   b.window_start,
                   b.window_end
            FROM fact_sales f
            JOIN dim_date  d USING (date_key)
            JOIN dim_store s USING (store_key)
            CROSS JOIN bounds b
            WHERE d.full_date BETWEEN b.window_start AND b.window_end
            GROUP BY s.store_id, s.store_name, s.region, b.window_start, b.window_end
            ORDER BY net_revenue DESC, s.store_id
            LIMIT 5
        """,
    },
    "q2_mom_revenue_change_by_category": {
        "question": "Month-over-month revenue change (%) by product category",
        "assumptions": [
            "Revenue = net revenue (returns included as negatives).",
            "Months only partly covered by the data are flagged with is_complete_month = 0. "
            "Comparing a partial month to a full one overstates the change, so read those rows with care.",
            "Products with no category in the source are reported under 'Unknown'.",
            "mom_change_pct is NULL for a category's first month (nothing to compare to).",
            "A category with no sales in a month is shown with 0 revenue rather than left out.",
        ],
        "sql": """
            WITH month_coverage AS (
                SELECT year_month,
                       COUNT(*) AS days_covered,
                       CAST(STRFTIME('%d', DATE(MIN(full_date), 'start of month', '+1 month', '-1 day'))
                            AS INTEGER) AS days_in_month
                FROM dim_date
                GROUP BY year_month
            ),
            sales AS (
                SELECT p.category,
                       d.year_month,
                       SUM(f.net_amount) AS net_revenue
                FROM fact_sales f
                JOIN dim_date    d USING (date_key)
                JOIN dim_product p USING (product_key)
                GROUP BY p.category, d.year_month
            ),
            -- Every category x every month, so a month with no sales shows 0
            -- instead of disappearing (which would make LAG compare the wrong months).
            monthly AS (
                SELECT c.category,
                       m.year_month,
                       COALESCE(s.net_revenue, 0) AS net_revenue
                FROM (SELECT DISTINCT category FROM dim_product) c
                CROSS JOIN month_coverage m
                LEFT JOIN sales s ON s.category = c.category AND s.year_month = m.year_month
            ),
            with_prior AS (
                SELECT m.*,
                       LAG(net_revenue) OVER (PARTITION BY category ORDER BY year_month) AS prior_net_revenue
                FROM monthly m
            )
            SELECT w.category,
                   w.year_month,
                   ROUND(w.net_revenue, 2)       AS net_revenue,
                   ROUND(w.prior_net_revenue, 2) AS prior_month_net_revenue,
                   ROUND(100.0 * (w.net_revenue - w.prior_net_revenue)
                         / NULLIF(ABS(w.prior_net_revenue), 0), 2) AS mom_change_pct,
                   c.days_covered,
                   c.days_in_month,
                   CASE WHEN c.days_covered = c.days_in_month THEN 1 ELSE 0 END AS is_complete_month
            FROM with_prior w
            JOIN month_coverage c USING (year_month)
            ORDER BY w.category, w.year_month
        """,
    },
    "q3_return_rate_by_store": {
        "question": "Return rate by store (return transactions / total transactions), flag > 10%",
        "assumptions": [
            "Total transactions includes the returns themselves.",
            f"is_flagged = 1 when the return rate is strictly greater than {RETURN_RATE_THRESHOLD:.0%}.",
        ],
        "sql": f"""
            SELECT s.store_id,
                   s.store_name,
                   COUNT(*)                                         AS total_transactions,
                   SUM(f.is_return)                                 AS return_transactions,
                   ROUND(100.0 * SUM(f.is_return) / COUNT(*), 2)    AS return_rate_pct,
                   CASE WHEN 1.0 * SUM(f.is_return) / COUNT(*) > {RETURN_RATE_THRESHOLD}
                        THEN 1 ELSE 0 END                           AS is_flagged
            FROM fact_sales f
            JOIN dim_store s USING (store_key)
            GROUP BY s.store_id, s.store_name
            ORDER BY return_rate_pct DESC, s.store_id
        """,
    },
    "q4_avg_transaction_value_by_region": {
        "question": "Average transaction value by region (excluding returns)",
        "assumptions": [
            "Transaction value = net_amount (what the customer was actually charged, after any discount).",
            "Guest transactions are included; only returns are excluded.",
            "Region for two Portland, OR stores was derived from state (see dim_store.region_is_derived).",
        ],
        "sql": """
            SELECT s.region,
                   ROUND(AVG(f.net_amount), 2) AS avg_transaction_value,
                   COUNT(*)                    AS transaction_count,
                   ROUND(SUM(f.net_amount), 2) AS net_revenue
            FROM fact_sales f
            JOIN dim_store s USING (store_key)
            WHERE f.is_return = 0
            GROUP BY s.region
            ORDER BY avg_transaction_value DESC
        """,
    },
    "q5_top_10_customers_lifetime_spend": {
        "question": "Top 10 customers by lifetime spend (excluding guests), with transaction count and AOV",
        "assumptions": [
            "Guest transactions (no customer_id) are excluded.",
            "Lifetime spend is net of the customer's returns.",
            "transaction_count and avg_order_value use purchases only; returns are shown separately. "
            "Each source transaction holds one product line, so a transaction is an order.",
            "'Lifetime' is limited to the ~90 days of history in the extract.",
        ],
        "sql": """
            SELECT f.customer_id,
                   ROUND(SUM(f.net_amount), 2)                                    AS lifetime_spend,
                   SUM(CASE WHEN f.is_return = 0 THEN 1 ELSE 0 END)              AS transaction_count,
                   ROUND(SUM(CASE WHEN f.is_return = 0 THEN f.net_amount END)
                         / NULLIF(SUM(CASE WHEN f.is_return = 0 THEN 1 ELSE 0 END), 0), 2)
                                                                                   AS avg_order_value,
                   SUM(f.is_return)                                               AS return_count,
                   ROUND(-COALESCE(SUM(CASE WHEN f.is_return = 1 THEN f.net_amount END), 0), 2)
                                                                                   AS returned_amount
            FROM fact_sales f
            WHERE f.is_guest = 0
            GROUP BY f.customer_id
            ORDER BY lifetime_spend DESC, f.customer_id
            LIMIT 10
        """,
    },
}


def run_query(conn: sqlite3.Connection, name: str) -> list[dict]:
    cur = conn.execute(QUESTIONS[name]["sql"])
    cols = [c[0] for c in cur.description]
    return [dict(zip(cols, row)) for row in cur.fetchall()]


def run_analytics(db_path: Path, output_path: Path) -> dict:
    """Run every question against the warehouse and write the results to JSON."""
    with closing(sqlite3.connect(db_path)) as conn, conn:
        first, last = conn.execute(
            "SELECT MIN(d.full_date), MAX(d.full_date) FROM fact_sales f JOIN dim_date d USING (date_key)"
        ).fetchone()
        results = {
            "generated_at": datetime.now().isoformat(timespec="seconds"),
            "data_window": {"first_sale_date": first, "last_sale_date": last},
            "questions": {
                name: {"question": q["question"], "assumptions": q["assumptions"],
                       "results": run_query(conn, name)}
                for name, q in QUESTIONS.items()
            },
        }
    output_path.write_text(json.dumps(results, indent=2))
    return results


if __name__ == "__main__":
    from config import OUTPUT_DIR

    out = run_analytics(OUTPUT_DIR / "warehouse.db", OUTPUT_DIR / "analytics.json")
    for name, q in out["questions"].items():
        print(f"\n== {name}")
        for row in q["results"]:
            print("  ", row)
