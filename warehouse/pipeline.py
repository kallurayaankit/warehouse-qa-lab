"""Full-snapshot pipeline with transactionally protected publication."""
import argparse
import csv
import json
from pathlib import Path

import duckdb

from .fixtures import HEADERS, generate

KEYS = {"customers": "customer_id", "orders": "order_id", "invoices": "invoice_id"}
CENT_COLUMNS = {
    name: [column for column in columns if column.endswith("_cents")]
    for name, columns in HEADERS.items()
}


def scalar(con, sql):
    return con.execute(sql).fetchone()[0]


def ingest(con, source):
    for name, columns in HEADERS.items():
        with (source / f"{name}.csv").open(newline="", encoding="utf-8-sig") as handle:
            reader = csv.DictReader(handle)
            if reader.fieldnames != columns:
                raise ValueError(f"{name}.csv: expected header {columns}")
            records = []
            for number, row in enumerate(reader, start=2):
                if None in row or any(value is None for value in row.values()):
                    raise ValueError(f"{name}.csv:{number}: incorrect field count")
                records.append([number, *[row[column] for column in columns]])
        con.execute(f"CREATE OR REPLACE TABLE raw.{name} "
                    f"(_row BIGINT, {', '.join(column + ' VARCHAR' for column in columns)})")
        if records:
            con.executemany(f"INSERT INTO raw.{name} VALUES "
                            f"({', '.join('?' for _ in range(len(columns) + 1))})", records)
        expressions = []
        for column in columns:
            value = f"nullif(trim({column}), '')"
            if column in CENT_COLUMNS[name]:
                # Reject decimal/exponent/negative inputs rather than silently rounding.
                value = (f"CASE WHEN regexp_full_match({value}, '[0-9]+') "
                         f"THEN try_cast({value} AS BIGINT) END")
            elif column == "order_date":
                value = (f"CASE WHEN regexp_full_match({value}, '[0-9]{{4}}-[0-9]{{2}}-[0-9]{{2}}') "
                         f"THEN try_cast({value} AS DATE) END")
            expressions.append(f"{value} AS {column}")
        con.execute(f"CREATE OR REPLACE TABLE stg.parsed_{name} AS "
                    f"SELECT _row, {', '.join(expressions)} FROM raw.{name}")


def validate_sources(con):
    con.execute("CREATE OR REPLACE TABLE audit.rejections "
                "(source VARCHAR, source_row BIGINT, rule VARCHAR)")
    def reject(name, rule, predicate):
        con.execute(f"INSERT INTO audit.rejections SELECT ?, _row, ? "
                    f"FROM stg.parsed_{name} WHERE {predicate}", [name, rule])

    for name, columns in HEADERS.items():
        reject(name, "required_fields", " OR ".join(f"{c} IS NULL" for c in columns))
        key = KEYS[name]
        reject(name, "duplicate_keys",
               f"{key} IN (SELECT {key} FROM stg.parsed_{name} "
               f"GROUP BY {key} HAVING count(*) > 1)")
    reject("invoices", "duplicate_order_billing",
           "order_id IN (SELECT order_id FROM stg.parsed_invoices "
           "GROUP BY order_id HAVING count(*) > 1)")
    reject("orders", "unknown_customer",
           "customer_id IS NOT NULL AND NOT EXISTS "
           "(SELECT 1 FROM stg.parsed_customers c WHERE c.customer_id = parsed_orders.customer_id)")
    reject("invoices", "unknown_order",
           "order_id IS NOT NULL AND NOT EXISTS "
           "(SELECT 1 FROM stg.parsed_orders o WHERE o.order_id = parsed_invoices.order_id)")
    reject("orders", "missing_invoice",
           "NOT EXISTS (SELECT 1 FROM stg.parsed_invoices i WHERE i.order_id = parsed_orders.order_id)")
    reject("orders", "order_balance",
           "CAST(net_cents AS HUGEINT) + tax_cents <> total_cents")
    reject("invoices", "invoice_balance",
           "CAST(paid_cents AS HUGEINT) + outstanding_cents <> billed_cents")
    reject("invoices", "order_invoice_balance",
           "EXISTS (SELECT 1 FROM stg.parsed_orders o "
           "WHERE o.order_id = parsed_invoices.order_id AND o.total_cents <> parsed_invoices.billed_cents)")
    for name in HEADERS:
        con.execute(f"CREATE OR REPLACE TABLE stg.{name} AS SELECT * "
                    f"FROM stg.parsed_{name} p WHERE NOT EXISTS "
                    "(SELECT 1 FROM audit.rejections r WHERE r.source = ? AND r.source_row = p._row)",
                    [name])


def run(source: Path, database: Path, report_path: Path) -> int:
    database.parent.mkdir(parents=True, exist_ok=True)
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report = {"status": "FAIL", "published": False, "checks": {}, "rejections": []}
    with duckdb.connect(str(database)) as con:
        con.execute("BEGIN")
        try:
            for schema in ("raw", "stg", "audit", "mart"):
                con.execute(f"CREATE SCHEMA IF NOT EXISTS {schema}")
            ingest(con, source)
            validate_sources(con)
            checks = report["checks"]
            rules = {
                "null_or_invalid_fields": "rule = 'required_fields'",
                "duplicate_keys": "rule IN ('duplicate_keys', 'duplicate_order_billing')",
                "referential_integrity": "rule IN ('unknown_customer', 'unknown_order', 'missing_invoice')",
                "financial_balance": "rule IN ('order_balance', 'invoice_balance', 'order_invoice_balance')",
            }
            for name, predicate in rules.items():
                checks[name] = scalar(con, f"SELECT count(*) FROM audit.rejections WHERE {predicate}")
            checks["rejected_rows"] = scalar(con,
                "SELECT count(*) FROM (SELECT DISTINCT source, source_row FROM audit.rejections)")
            counts = {}
            for name in HEADERS:
                raw = scalar(con, f"SELECT count(*) FROM raw.{name}")
                accepted = scalar(con, f"SELECT count(*) FROM stg.{name}")
                rejected = scalar(con,
                    f"SELECT count(DISTINCT source_row) FROM audit.rejections WHERE source = '{name}'")
                counts[name] = {"raw": raw, "accepted": accepted, "rejected": rejected}
            report["counts"] = counts
            checks["empty_sources"] = sum(v["raw"] == 0 for v in counts.values())
            checks["row_accounting"] = sum(
                abs(v["raw"] - v["accepted"] - v["rejected"]) for v in counts.values())
            report["rejections"] = [
                {"source": name, "csv_line": line, "rule": rule}
                for name, line, rule in con.execute(
                    "SELECT * FROM audit.rejections ORDER BY source, source_row, rule").fetchall()
            ]
            if any(checks.values()):
                con.execute("ROLLBACK")
            else:
                con.execute(Path(__file__).with_name("mart.sql").read_text(encoding="utf-8"))
                checks["mart_row_counts"] = sum(
                    abs(scalar(con, f"SELECT count(*) FROM mart.{mart}") - counts[source_name]["accepted"])
                    for mart, source_name in (
                        ("dim_customer", "customers"), ("fact_order", "orders"), ("fact_invoice", "invoices")))
                checks["mart_null_keys"] = scalar(con,
                    "SELECT count(*) FROM mart.fact_invoice WHERE invoice_id IS NULL OR order_id IS NULL "
                    "OR customer_key IS NULL OR date_key IS NULL")
                checks["mart_duplicate_keys"] = scalar(con,
                    "SELECT count(*) FROM (SELECT invoice_id FROM mart.fact_invoice "
                    "GROUP BY invoice_id HAVING count(*) <> 1)")
                checks["mart_referential_integrity"] = scalar(con,
                    "SELECT count(*) FROM mart.fact_invoice i LEFT JOIN mart.fact_order o USING(order_id) "
                    "LEFT JOIN mart.dim_customer c ON i.customer_key = c.customer_key "
                    "LEFT JOIN mart.dim_date d ON i.date_key = d.date_key "
                    "WHERE o.order_id IS NULL OR c.customer_key IS NULL OR d.date_key IS NULL")
                checks["mart_financial_reconciliation"] = scalar(con,
                    "SELECT abs((SELECT sum(total_cents) FROM stg.orders) - "
                    "(SELECT sum(billed_cents) FROM mart.fact_invoice)) + "
                    "abs((SELECT sum(net_cents) FROM stg.orders) - (SELECT sum(net_cents) FROM mart.fact_order)) + "
                    "abs((SELECT sum(tax_cents) FROM stg.orders) - (SELECT sum(tax_cents) FROM mart.fact_order)) + "
                    "abs((SELECT sum(total_cents) FROM stg.orders) - (SELECT sum(total_cents) FROM mart.fact_order)) + "
                    "abs((SELECT sum(paid_cents) FROM stg.invoices) - (SELECT sum(paid_cents) FROM mart.fact_invoice)) + "
                    "abs((SELECT sum(outstanding_cents) FROM stg.invoices) - "
                    "(SELECT sum(outstanding_cents) FROM mart.fact_invoice))")
                totals = con.execute("SELECT sum(billed_cents), sum(paid_cents), sum(outstanding_cents) "
                                     "FROM mart.fact_invoice").fetchone()
                report["totals_cents"] = dict(zip(("billed", "paid", "outstanding"), totals))
                if any(checks.values()):
                    con.execute("ROLLBACK")
                else:
                    con.execute("COMMIT")
                    report.update(status="PASS", published=True)
        except Exception as exc:
            con.execute("ROLLBACK")
            report["error"] = str(exc)
    report_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(f"{report['status']} published={str(report['published']).lower()}")
    for name, count in report["checks"].items():
        print(f"  {name}: {count}")
    if "error" in report:
        print(f"  error: {report['error']}")
    print(f"Report: {report_path}")
    return 0 if report["published"] else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    fixture = commands.add_parser("generate", help="Write deterministic synthetic CSV fixtures")
    fixture.add_argument("--output", type=Path, default=Path("build/input"))
    fixture.add_argument("--inject", choices=["balance"])
    load = commands.add_parser("run", help="Validate and atomically publish a full snapshot")
    load.add_argument("--input", type=Path, default=Path("build/input"))
    load.add_argument("--db", type=Path, default=Path("build/warehouse.duckdb"))
    load.add_argument("--report", type=Path, default=Path("build/report.json"))
    args = parser.parse_args()
    if args.command == "generate":
        generate(args.output, args.inject)
        print(f"Synthetic fixtures: {args.output}")
        return 0
    return run(args.input, args.db, args.report)