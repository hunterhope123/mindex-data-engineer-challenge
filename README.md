# Retail Sales Pipeline — Mindex Data Engineer Code Challenge

A small, production-minded pipeline that profiles three legacy CSV exports, cleans them,
models them as a star schema in SQLite, and answers five business questions.

The original challenge brief is kept in [`docs/CHALLENGE.md`](docs/CHALLENGE.md).

## Quick start

Requires Python 3.10+.

```bash
pip install -r requirements.txt
python src/pipeline.py        # profile -> clean -> load -> analytics
pytest                        # 23 tests
```

Outputs are written to `output/` (git-ignored, regenerated on every run):

| File | What it is |
|---|---|
| `profiling_report.json` | Part 1: quality profile of each raw source |
| `data_quality_log.json` | Part 2: every issue found, with count and action taken |
| `warehouse.db` | Part 3: star schema plus staging and rejects tables |
| `analytics.json` | Part 4: answers to the five questions, with assumptions |

`python src/pipeline.py --extract-date YYYY-MM-DD` changes the date that "future" is judged against (see [the date decision](#a-decision-worth-calling-out-what-today-means)).

---

## Architecture

```
 data/raw/*.csv                          (raw: never modified)
      │
      ▼
 ┌──────────────┐   profiling_report.json
 │ profiler.py  │──────────────────────────► what is wrong, and how much
 └──────────────┘
      │
      ▼
 ┌──────────────┐   data_quality_log.json
 │ cleaner.py   │──────────────────────────► every rule that fired, with counts
 └──────────────┘
      │   clean rows            rejected rows (+ reason)
      ▼                               │
 ┌──────────────┐                     │
 │ loader.py    │◄────────────────────┘
 └──────────────┘
      │   warehouse.db
      │    ├─ staging / audit: stg_transactions, stg_stores, stg_products,
      │    │                   rejected_transactions, data_quality_issues
      │    └─ star schema:     fact_sales, dim_date, dim_store, dim_product,
      │                        product_catalog_price
      │   + 7 post-load validation checks (pipeline stops on failure)
      ▼
 ┌──────────────┐
 │ analytics.py │──────────────────────────► analytics.json
 └──────────────┘
```

This is a layered (medallion-style) design in miniature: **raw → cleaned/staged → modeled**.
Each layer can be inspected on its own, and the staging and rejects tables mean any number in
the star schema can be traced back to a source row.

| Module | Responsibility |
|---|---|
| `src/config.py` | Paths, and how raw files are read (IDs and codes as text, so `0938` is not turned into `938`) |
| `src/profiler.py` | `profile(df, name)`: generic quality summary for any DataFrame |
| `src/cleaner.py` | Cleaning and validation rules; produces clean rows, rejects and the issue log |
| `src/loader.py` | Star schema DDL, surrogate keys, load and post-load validation |
| `src/analytics.py` | The five business questions as SQL |
| `src/pipeline.py` | Runs the four steps in order |

---

## Part 1 — Profiling

`profile(df, name, key_columns=None, as_of=None)` works on any DataFrame and returns:

- row count, column count, exact duplicate row count
- per column: dtype, null count and %, distinct count
- numeric columns: min, max, mean, zero count, negative count
- date columns (detected by name, or by ≥80% of values parsing): min, max, future-date count, unparseable count

Plus a few additions that found real problems here:

- **Value shapes.** Each value is reduced to a pattern (digits → `9`, letters → `A`), and the top patterns are reported. This surfaced the three date formats (`9999-99-99`, `99/99/9999`, `99-99-9999`) and the 4-digit zip (`9999`) without writing a rule for either.
- **Numbers stored as text.** `total_amount` is flagged as `numeric_as_text`, because 25 values look like `$305.92`. Its numeric stats are still reported.
- **Exact duplicates vs. conflicting keys.** With `key_columns` given, the profiler separates exact copies (harmless) from keys that repeat with *different* values (S007, P005), where dropping a row means choosing a winner.

Cross-table checks (unknown stores and products, prices that disagree with the catalog) need more than one table, so they live in the cleaner.

---

## Part 2 — Data quality findings

Every row below is produced by the code (`data_quality_log.json`), so the counts match what the pipeline actually did.

**Transactions: 505 raw rows = 474 loaded + 31 rejected.** The pipeline checks that this adds up and stops if it doesn't.

| Issue | File | Count | Decision | Rationale |
|---|---|---|---|---|
| Exact duplicate rows (same ID and values) | transactions.csv | 15 | Rejected; first copy kept | Same transaction exported twice. Keeping both would double-count revenue. |
| Dated after the extract date (Jun 10–27) | transactions.csv | 3 | Rejected | The extract was cut on 2026-06-02, so these dates can't be real sales. Likely a keying or system-clock error. |
| Unknown `store_id` (S016–S019) | transactions.csv | 5 | Rejected to `rejected_transactions` | No store to join to. These are likely real sales ($1,266), so they are held for reload once the store reference data is fixed, not deleted. |
| Unknown `product_id` (P031, P032) | transactions.csv | 3 | Rejected to `rejected_transactions` | Same reasoning ($803 held). |
| Zero quantity and $0 amount | transactions.csv | 5 | Rejected | No sales value, and they would inflate transaction counts and the return-rate denominator. Probably voided tickets. |
| Mixed date formats (`MM/DD/YYYY`, `DD-MM-YYYY`) | transactions.csv | 20 | Parsed; raw value kept in staging | The separator tells the formats apart (slash = US order, dash with year last = European order), so no value is ambiguous. Anything that matches no known format is rejected, not guessed. |
| `total_amount` as text with `$` | transactions.csv | 25 | Stripped `$` and `,`, cast to number | Formatting difference only; the value is intact. |
| `total_amount` ≠ quantity × unit_price | transactions.csv | 20 | Kept; `total_amount` used as revenue; `is_discounted` flag and `discount_amount` stored | `total_amount` is what the register charged, so it is the revenue. The difference (5–20% lower) looks like unrecorded discounts. Keeping the gap visible is better than "fixing" either number. |
| Negative quantity and amount (returns) | transactions.csv | 30 | Kept; `is_return` flag | Returns are valid business events and must reduce net revenue. |
| Blank `customer_id` | transactions.csv | 40 | Kept; `is_guest` flag | A blank means guest checkout, which is valid data, not an error. Excluded only from customer-level analytics. |
| Same `store_id` S007, two names | stores.csv | 1 | First row kept ("Downtown Rochester"); other name logged | Every other attribute agrees, so the choice affects only the display name. |
| Blank `region` (S013, S014) | stores.csv | 2 | Derived from state (OR → West); `region_is_derived` flag | The four region names in the file are the U.S. Census regions, and every store that has a region matches the Census map. This is a published standard, not a guess. |
| Malformed zip `0938` (S003) | stores.csv | 1 | `zip_code` set to NULL; raw value kept; `zip_is_valid` flag | The missing digit can't be known, so it isn't invented. Zip isn't used in any analysis. |
| Exact duplicate row (P012) | products.csv | 1 | Dropped | Bad extract; the rows are identical. |
| Blank `category` (P003, P009, P016, P023, P029) | products.csv | 5 | Set to `Unknown`; `category_is_missing` flag | `Unknown` keeps the revenue visible in category reports instead of hiding it. See the note on suppliers below. |
| `unit_price = 0.00` (P027) | products.csv | 1 | Treated as missing; list price taken from actual sales ($195.34) | Every P027 sale was at $195.34, so $0 is a placeholder, not a price. |
| Two catalog prices (P005: $141.61 and $150.11) | products.csv | 1 | One `dim_product` row; list price $141.61; both prices kept in `product_catalog_price` | No effective dates, so the file can't say which price is current. Every P005 sale was at $141.61. See the [modeling notes](#products-with-more-than-one-price). |

**How blanks are handled.** Each blank is handled by asking, in order:
(1) does the blank mean something? (guest checkout: keep it);
(2) can it be derived from an authoritative rule? (region from state: derive and flag);
(3) otherwise it is missing data: keep the row, label it `Unknown` or NULL, flag it and report it to the source owner.
A row is rejected only when it can't be used at all: no valid date, amount, or link to a store or product.

**Supplier pattern (not used).** In this file every supplier maps to exactly one category
(e.g. SUP005 is always Office Supplies), so the 5 blank categories *could* be filled in from the supplier.
I didn't, because that is a pattern across 25 products, not a confirmed business rule, and a wrong guess
would quietly move revenue between categories. It is the first question I'd ask the client.

### A decision worth calling out: what "today" means

The brief asks for future dates "relative to today". The data was extracted on **2026-06-02**
(the last normal sale is 2026-06-01), but the pipeline may run months later. Judged against the
run date, the three rows dated Jun 10–27 look valid, but when the file was cut they were impossible.

So the pipeline judges dates against the **extract date** (`EXTRACT_DATE` in `cleaner.py`,
overridable with `--extract-date`). The profiler's `as_of` parameter defaults to the real today, as the brief
asks, and the pipeline passes the extract date. In production the extract date would come from
the file's metadata or a load manifest rather than a constant.

---

## Part 3 — Data model

### Star schema

```
                 ┌─────────────┐
                 │  dim_date   │
                 │ date_key PK │
                 └──────┬──────┘
                        │
┌─────────────┐  ┌──────┴───────────┐  ┌──────────────┐   ┌───────────────────────┐
│  dim_store  │  │   fact_sales     │  │ dim_product  │   │ product_catalog_price │
│ store_key PK├──┤ transaction_id PK├──┤product_key PK├───┤ product_key, price PK  │
└─────────────┘  └──────────────────┘  └──────────────┘   └───────────────────────┘
```

**`fact_sales`**: grain is **one row per transaction** (a sale or a return). 474 rows.

| Column | Notes |
|---|---|
| `transaction_id` | PK, natural key from source |
| `date_key`, `store_key`, `product_key` | FKs to the dimensions |
| `customer_id` | NULL = guest. Kept on the fact; with no customer attributes in the source, a customer dimension would only hold the ID. |
| `quantity` | negative for returns |
| `unit_price` | price **actually charged** on this sale |
| `gross_amount` | quantity × unit_price |
| `discount_amount` | gross − net |
| `net_amount` | what was charged; the revenue measure; negative for returns |
| `is_return`, `is_guest`, `is_discounted` | 0/1 flags |

**`dim_date`**: every calendar day from the first to the last sale (2026-03-05 → 2026-06-01, 89 days),
including days with no sales. Key `YYYYMMDD`, plus year, quarter, month, `year_month`, ISO week, day of week, weekend flag.

**`dim_store`** (15 rows) and **`dim_product`** (30 rows): one row per store or product, with an integer surrogate key,
the cleaned attributes and the data quality flags (`region_is_derived`, `zip_is_valid`, `category_is_missing`, `list_price_source`).
Surrogate keys are assigned in natural-key order, so they are the same on every run. They also mean the
dimensions can later track history (several rows per store) without changing the fact table.

**Staging and audit tables:** `stg_transactions`, `stg_stores`, `stg_products` (cleaned rows with the original raw values and flags),
`rejected_transactions` (every excluded row with `reject_reason`) and `data_quality_issues`.

### Products with more than one price

Price belongs on the **fact**, not the dimension. `fact_sales.unit_price` and `net_amount` record what each
customer actually paid, so revenue never depends on which catalog price is "right".

`dim_product.list_price` is reference only. Where the catalog is clear it is the catalog price; where it is
wrong or conflicting it is resolved from actual sales, and `list_price_source` says which. Every distinct
catalog price is kept in `product_catalog_price`, so nothing is thrown away.

I deliberately did **not** build a full price-history (Type 2) dimension: the source has no effective dates,
so any start and end dates would be invented. If the client can provide them, `product_catalog_price` becomes
that history table.

### Returns

Returns are rows in `fact_sales` with negative `quantity` and `net_amount` and `is_return = 1`. Summing
`net_amount` gives net revenue with returns already deducted, and the flag makes it easy to count or exclude them.
The source doesn't say which original sale a return belongs to, so returns can't be linked back. Every return is
also dated the same day as an identical sale, which is unusual and worth checking with the client.

### Excluded records

31 transactions are excluded from `fact_sales` and kept in `rejected_transactions` with their reasons:
15 exact duplicates, 5 zero-quantity, 3 after the extract date, 5 unknown store, 3 unknown product.
Excluding $2,069 of unknown-store and unknown-product sales understates revenue. That is a known gap,
logged and recoverable, rather than revenue that silently vanishes.

### Post-load validation

After every load the pipeline checks, and stops if any check fails:
fact row count = clean row count; fact net revenue = clean net revenue (to the cent); no fact row is missing a
date, store or product; `dim_date` has no gaps; and clean + rejected rows = raw rows.

---

## Part 4 — Analytics

**SQL, not pandas.** The queries run against the warehouse, which proves the model actually answers the
questions. They use only standard SQL (CTEs, window functions), so they would run on any SQL warehouse, and an analyst can
read and reuse them without Python. Python only runs them and writes `analytics.json`, which stores each
answer next to its assumptions.

| # | Question | How it's answered |
|---|---|---|
| 1 | Top 5 stores, last 30 days | Window = the last 30 days **in the data** (May 3 – Jun 1), not 30 days before the run date. Net revenue, so returns reduce it. |
| 2 | Month-over-month change by category | Uses `LAG()` over a full category × month grid, so a month with no sales counts as $0 instead of being skipped. Partial months are flagged (`is_complete_month`). |
| 3 | Return rate by store | Returns ÷ all transactions (returns included). Flag when > 10%. |
| 4 | Average transaction value by region | Average `net_amount`, returns excluded, guests included. |
| 5 | Top 10 customers | Guests excluded. Lifetime spend is net of returns. Transaction count and average order value use purchases only. Each transaction is one product line, so a transaction is an order. |

**Headline results**

- **Top stores (May 3 – Jun 1):** Southpark Meadows $7,342 · Galleria at Crystal Run $6,770 · Eastview Mall $5,865 · Lloyd Center $4,979 · The Domain $4,938
- **Month over month:** April → May is the only full-month comparison: Electronics +70%, Home & Garden +71%, Food & Beverage +31%, Apparel +30%, Office Supplies −39%. June shows about −100% because it has one day of data; it's flagged, not a real drop.
- **Return rate > 10%:** Alderwood Mall 15.4%, Lakeside Shopping Ctr 12.5%, Galleria at Crystal Run 11.6%. These rest on small numbers (4 returns out of 26 transactions at Alderwood), so they are a reason to look closer, not a conclusion.
- **Average transaction value:** Northeast $389 · South $384 · Midwest $376 · West $364
- **Top customer:** CUST0213, $3,077.96 over 4 orders

Things to keep in mind: "lifetime" means the ~90 days in the extract; the 5 `Unknown`-category products
show up as their own category; and excluded orphan sales aren't in any store's totals.

---

## Part 5 — Tests

```bash
pytest -v
```

23 tests, each with a small hand-built input and an answer worked out in advance:

- **Profiler (7):** empty DataFrame, all-null column, zero and negative counts, mixed date formats with future dates,
  currency text in a numeric column, exact duplicates vs. conflicting keys, leading-zero codes kept as text.
- **Cleaner (7):** date formats resolve to the same day, currency parsing, zip validation, store dedupe and
  region derivation, product price resolution, every transaction kept or rejected with the right reason, discount and guest flags.
- **Loader (3):** `dim_date` fills days without sales, the loaded star reconciles to the clean data, reloading is idempotent.
- **Analytics (6):** a mini warehouse loaded into in-memory SQLite, with each of the five questions checked against
  hand-computed results (including the 30-day boundary and guest exclusion), plus a test that a month with no sales shows $0.

---

## Productionizing this

What I'd change to run this daily for a client:

**Orchestration.** Run each step (profile → clean → load → analytics) as a separate task in a scheduler,
with dependencies, retries and alerting on failure. The steps already communicate only through files and tables,
so they split cleanly. The extract date would come from the file's metadata or a load manifest, not a constant.

**Incremental loads.** A full rebuild is right for 500 rows but not for years of sales. I would:
- land each new extract with its own load ID, keeping the raw files unchanged;
- merge (upsert) into `fact_sales` on `transaction_id`, so reprocessing a file is safe;
- handle late-arriving sales and returns by reprocessing a rolling window of recent dates;
- **retry rejected rows** when reference data arrives: a sale for an unknown store loads automatically once the store appears;
- track changes to store and product attributes over time (Type 2) once the source provides effective dates.

**Observability.**
- A run log table: run ID, extract date, rows in, loaded, rejected, revenue loaded, duration.
- Track data quality counts over time and alert on change: if rejects jump from 31 to 300, something upstream broke even though the pipeline "succeeded".
- Keep the post-load reconciliation checks as hard gates, and add freshness checks (alert if no new extract arrives).
- Schema checks at ingestion, so a renamed or retyped column fails loudly instead of loading as NULL.

**Engineering.**
- Run the tests in CI on every pull request.
- Keep thresholds (return-rate flag, tolerances) in config, not code.
- Keep credentials in a secrets manager.
- Give each table a documented owner and data dictionary.

**Feedback to the source.** Most of these issues should be fixed where they start. I'd send the source owners
the issue log as a regular report: duplicate exports, missing reference data, free-text dates, a $0 catalog price.

---

## With more time

- **Questions for the client:** Is supplier → category a real rule? Which P005 price is current, and since when?
  Can returns be linked to their original sale? Where do S016–S019 and P031–P032 come from?
- A customer dimension, if customer attributes exist.
- Return rates with minimum sample sizes or confidence intervals, so small stores aren't flagged on two or three returns.
- Move the cleaning rules into a declarative config (rule name, check, action), so adding a rule doesn't mean changing code.
- Property-based tests for the parsers (random date and amount strings).
- A short data dictionary for each warehouse table.

## Assumptions

- The extract date is 2026-06-02 (the day after the last normal sale, and the date the seed script uses).
- Slash dates are U.S. order (MM/DD/YYYY) and dash dates with the year last are European order (DD-MM-YYYY), going by how each format is written.
- When `total_amount` disagrees with quantity × price, `total_amount` is what was charged.
- Regions follow U.S. Census regions, which is what every populated row in the source already does.
