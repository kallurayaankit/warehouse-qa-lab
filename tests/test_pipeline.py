"""CLI integration tests: actual CSVs, real DuckDB, and process exit codes."""
import csv
import json
import subprocess
import sys
from pathlib import Path

import duckdb
import pytest

ROOT = Path(__file__).resolve().parents[1]


def cli(*args):
    return subprocess.run([sys.executable, "-m", "warehouse", *map(str, args)],
                          cwd=ROOT, capture_output=True, text=True)


@pytest.fixture
def workspace(tmp_path):
    source = tmp_path / "input"
    result = cli("generate", "--output", source)
    assert result.returncode == 0, result.stderr
    return source, tmp_path / "warehouse.duckdb", tmp_path / "report.json"


def load(workspace):
    source, database, report = workspace
    result = cli("run", "--input", source, "--db", database, "--report", report)
    return result, json.loads(report.read_text())


def change(source, table, transform):
    path = source / f"{table}.csv"
    with path.open(newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle)
        fields = reader.fieldnames
        rows = list(reader)
    transform(rows)
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def snapshot(database):
    with duckdb.connect(str(database), read_only=True) as con:
        tables = ["raw.orders", "stg.orders", "mart.dim_customer", "mart.dim_date",
                  "mart.fact_order", "mart.fact_invoice", "mart.daily_billing"]
        return {table: con.execute(f"SELECT * FROM {table} ORDER BY ALL").fetchall() for table in tables}


def test_valid_load_and_repeat_are_identical(workspace):
    result, report = load(workspace)
    assert result.returncode == 0, result.stdout + result.stderr
    assert report["published"] is True
    assert all(count == 0 for count in report["checks"].values())
    assert report["totals_cents"] == {"billed": 44548, "paid": 38774, "outstanding": 5774}
    assert report["counts"]["orders"] == {"raw": 6, "accepted": 6, "rejected": 0}
    before = snapshot(workspace[1])
    assert len(before["mart.dim_customer"]) == 3
    assert len(before["mart.fact_order"]) == 6
    assert before["mart.fact_order"][0] == ("O001", 1, 20260101, 10000, 1000, 11000)
    assert load(workspace)[0].returncode == 0
    assert snapshot(workspace[1]) == before


@pytest.mark.parametrize(("table", "column", "value", "rule"), [
    ("orders", "customer_id", "", "required_fields"),
    ("orders", "order_id", "O002", "duplicate_keys"),
    ("customers", "customer_id", "C002", "duplicate_keys"),
    ("invoices", "invoice_id", "I002", "duplicate_keys"),
    ("invoices", "order_id", "O002", "duplicate_order_billing"),
    ("orders", "customer_id", "C999", "unknown_customer"),
    ("invoices", "order_id", "O999", "unknown_order"),
    ("orders", "order_date", "2026-02-30", "required_fields"),
    ("orders", "net_cents", "1.5", "required_fields"),
    ("orders", "net_cents", "-1", "required_fields"),
    ("orders", "net_cents", "999999999999999999999", "required_fields"),
    ("orders", "total_cents", "1", "order_balance"),
    ("invoices", "outstanding_cents", "1", "invoice_balance"),
    ("invoices", "billed_cents", "1", "order_invoice_balance"),
])
def test_bad_rows_fail_and_preserve_last_valid_snapshot(workspace, table, column, value, rule):
    assert load(workspace)[0].returncode == 0
    before = snapshot(workspace[1])
    change(workspace[0], table, lambda rows: rows[0].update({column: value}))
    result, report = load(workspace)
    assert result.returncode == 1
    assert report["published"] is False
    assert report["checks"]["rejected_rows"] > 0
    assert report["checks"]["row_accounting"] == 0
    assert any(item["rule"] == rule and item["csv_line"] == 2 for item in report["rejections"])
    assert snapshot(workspace[1]) == before


def test_injected_demo_fails_without_publishing(workspace):
    assert cli("generate", "--output", workspace[0], "--inject", "balance").returncode == 0
    result, report = load(workspace)
    assert result.returncode == 1
    assert report["checks"]["financial_balance"] == 1
    assert report["counts"]["invoices"] == {"raw": 6, "accepted": 5, "rejected": 1}
    with duckdb.connect(str(workspace[1]), read_only=True) as con:
        assert con.execute("SELECT count(*) FROM information_schema.tables WHERE table_schema = 'mart'").fetchone()[0] == 0


def test_empty_input_fails(workspace):
    change(workspace[0], "customers", lambda rows: rows.clear())
    result, report = load(workspace)
    assert result.returncode == 1
    assert report["checks"]["empty_sources"] == 1


def test_missing_invoice_fails(workspace):
    change(workspace[0], "invoices", lambda rows: rows.pop())
    result, report = load(workspace)
    assert result.returncode == 1
    assert any(item["rule"] == "missing_invoice" for item in report["rejections"])


def test_malformed_header_preserves_last_valid_snapshot(workspace):
    assert load(workspace)[0].returncode == 0
    before = snapshot(workspace[1])
    (workspace[0] / "orders.csv").write_text("unexpected\nvalue\n")
    result, report = load(workspace)
    assert result.returncode == 1
    assert "expected header" in report["error"]
    assert snapshot(workspace[1]) == before


def test_valid_changed_snapshot_replaces_instead_of_appending(workspace):
    assert load(workspace)[0].returncode == 0
    change(workspace[0], "customers", lambda rows: rows[0].update(segment="enterprise"))
    assert load(workspace)[0].returncode == 0
    with duckdb.connect(str(workspace[1]), read_only=True) as con:
        assert con.execute("SELECT count(*) FROM mart.dim_customer").fetchone()[0] == 3
        assert con.execute("SELECT segment FROM mart.dim_customer WHERE customer_id = 'C001'").fetchone()[0] == "enterprise"