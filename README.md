# Warehouse QA Lab

[![Warehouse QA](https://github.com/kallurayaankit/warehouse-qa-lab/actions/workflows/ci.yml/badge.svg)](https://github.com/kallurayaankit/warehouse-qa-lab/actions/workflows/ci.yml)

A **new independent portfolio sample using entirely synthetic data**. This is not employer, client, or commercial project experience.

A runnable DuckDB warehouse for orders and billing, with a quality gate that rejects invalid snapshots before publication. The small dataset makes every calculation inspectable: three fictional customer IDs, six orders, and six invoices. No personal records, company source material, credentials, or application details are included.

## Run it

Requires Python 3.12. Tested locally with Python **3.12.14**, DuckDB **1.4.3**, and pytest **8.4.2**. Direct dependencies are pinned in [requirements.txt](requirements.txt); CI selects Python 3.12. Transitive test dependencies and Actions runner images are not locked.

```sh
git clone https://github.com/kallurayaankit/warehouse-qa-lab.git
cd warehouse-qa-lab
python -m venv .venv
# macOS/Linux:
source .venv/bin/activate
# Windows PowerShell instead:
# .\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
python -m warehouse generate
python -m warehouse run
python -m pytest -q
```

If PowerShell activation is restricted, use `.venv\Scripts\python.exe` in place of `python`; changing execution policy is unnecessary.

The successful run builds `build/warehouse.duckdb` and `build/report.json`. Running the same snapshot again replaces tables and yields identical rows, without appending duplicates.

## Data flow and grain

```mermaid
flowchart LR
  A[Synthetic CSV snapshots] --> B[raw: strings + CSV line]
  B --> C[stg.parsed: trim + strict typed values]
  C --> D[audit: row rejection rules]
  D --> E[stg: accepted records]
  E --> F{All source gates pass?}
  F -->|yes| G[mart: dimensions + facts + daily billing]
  G --> H{Mart reconciliation passes?}
  H -->|yes| I[Commit entire snapshot]
  F -->|no| J[Rollback + failure JSON]
  H -->|no| J
```

| Table | Grain / purpose |
| --- | --- |
| `raw.customers/orders/invoices` | One row per CSV record, retaining source line number and unmodified strings |
| `stg.parsed_*` | Typed candidates; blank or invalid required values become NULL |
| `audit.rejections` | One source line and violated rule; a line can have multiple rules |
| `stg.customers/orders/invoices` | Candidates with no row-level rejection |
| `mart.dim_customer` | One customer, with deterministic ordered surrogate key |
| `mart.dim_date` | One order date, using YYYYMMDD integer key |
| `mart.fact_order` | One order, customer/date keys and integer-cent net/tax/total |
| `mart.fact_invoice` | One invoice per order, with billed/paid/outstanding cents |
| `mart.daily_billing` | Date and customer segment aggregate |

The Python [loader and gates](warehouse/pipeline.py) orchestrate the transaction. [mart.sql](warehouse/mart.sql) contains dimensional transformations. [fixtures.py](warehouse/fixtures.py) creates deterministic source files.

## Quality contract

All check metrics are violation counts or absolute cent differences; **zero means pass**.

- Required fields: whitespace-only IDs, invalid calendar dates, malformed or overflowing cents fail. Cents accept nonnegative integer strings only, avoiding decimal rounding.
- Uniqueness: natural customer/order/invoice IDs; also one invoice per order. Every occurrence of a duplicated key is rejected rather than silently deduplicated.
- Referential integrity: orders require customers, invoices require orders, and every order requires an invoice.
- Financial equations: `net + tax = total`, `paid + outstanding = billed`, and invoice billed cents equal the linked order total.
- Rejection gate: zero rejected rows. Counts reconcile independently for each source: `raw = accepted + distinct rejected lines`.
- Nonempty sources: an empty snapshot cannot produce a vacuous pass.
- Mart validation: source-to-mart row counts, invoice key nulls/duplicates, dimension/order references, and net/tax/total/billed/paid/outstanding reconciliation.

The raw, staging, audit, and mart changes share one transaction. A failure rolls all changes back, retaining the last valid database snapshot. On a first failed run, no warehouse tables are committed. Rejected source line numbers and rules survive in the JSON report; the source CSV is retained for inspection. Failed rows are **not** persisted inside the rolled-back database. A successful snapshot has an empty rejection table.

## Prove a failure

```sh
python -m warehouse generate --output build/bad --inject balance
python -m warehouse run --input build/bad --db build/bad.duckdb --report build/bad-report.json
```

The generator changes the first invoice's outstanding balance from 0 to 1 cent. The second command deliberately returns **exit code 1**. The good run returns **0**.

Observed output excerpts:

```text
PASS published=true
  financial_balance: 0
  rejected_rows: 0
  row_accounting: 0
  mart_financial_reconciliation: 0

FAIL published=false
  financial_balance: 1
  rejected_rows: 1
  row_accounting: 0
```

The failure report identifies `invoices.csv`, line **2**, rule `invoice_balance`. Full generated example reports: [pass](examples/pass-report.json) and [fail](examples/fail-report.json). These are local-run evidence; the badge and [Actions page](https://github.com/kallurayaankit/warehouse-qa-lab/actions) show independent CI status.

The valid snapshot totals are **44,548 billed cents**, **38,774 paid cents**, and **5,774 outstanding cents**.

## Inspect the warehouse

```sh
python -c "import duckdb; c=duckdb.connect('build/warehouse.duckdb',read_only=True); print(c.execute('SELECT * FROM mart.daily_billing ORDER BY full_date, segment').fetchall())"
```

## Tests and CI

[20 CLI integration tests](tests/test_pipeline.py) passed locally. They create actual CSV files, invoke `python -m warehouse` in subprocesses, and query a real DuckDB database. Tests cover expected dimensional rows and totals, repeated and changed snapshots, malformed headers, empty sources, nulls, duplicate keys, orphan references, missing invoices, invalid dates/cents, financial errors, the injected demo, and exact preservation of the previous snapshot after failure.

[GitHub Actions](.github/workflows/ci.yml) runs the suite on Ubuntu/Python 3.12, executes the documented good run, verifies that the injected-bad run exits 1 with the expected financial failure, and uploads both quality reports. A green workflow means the deliberate negative case failed exactly as expected.

## Scope and tradeoffs

This is a compact single-writer, full-refresh demonstration with one invoice per order and one synthetic currency. Integer cents avoid floating-point money comparisons. The fixture's 10% tax calculation is invented test data, not tax guidance.

There is no cloud service, real payment processing, incremental CDC, refunds, partial/multiple invoices, FX conversion, slowly changing dimension history, orchestration server, or production-scale performance claim. Customer surrogate keys are deterministic within a snapshot but can shift when the customer set changes; facts are rebuilt in the same transaction. The example report file is overwritten on each run unless a different `--report` path is provided. Concurrent writers and operational recovery from disk/permission errors are outside scope.

DuckDB references: [transactions](https://duckdb.org/docs/current/sql/statements/transactions) and [type casting](https://duckdb.org/docs/current/sql/expressions/cast).