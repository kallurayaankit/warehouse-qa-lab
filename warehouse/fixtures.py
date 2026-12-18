"""Deterministic, entirely synthetic source snapshots."""
import csv
from pathlib import Path

HEADERS = {
    "customers": ["customer_id", "segment"],
    "orders": ["order_id", "customer_id", "order_date", "net_cents", "tax_cents", "total_cents"],
    "invoices": ["invoice_id", "order_id", "billed_cents", "paid_cents", "outstanding_cents"],
}


def generate(destination: Path, inject: str | None = None) -> None:
    destination.mkdir(parents=True, exist_ok=True)
    rows = {"customers": [["C001", "retail"], ["C002", "business"], ["C003", "retail"]],
            "orders": [], "invoices": []}
    for i, net in enumerate([10000, 2500, 8000, 4999, 12000, 3000], start=1):
        tax = net // 10
        total = net + tax
        paid = total if i % 2 else total // 2
        rows["orders"].append([f"O{i:03}", f"C{(i - 1) % 3 + 1:03}",
                               f"2026-01-{i:02}", net, tax, total])
        rows["invoices"].append([f"I{i:03}", f"O{i:03}", total, paid, total - paid])
    if inject == "balance":
        rows["invoices"][0][4] = 1  # billed != paid + outstanding
    for name, records in rows.items():
        with (destination / f"{name}.csv").open("w", newline="", encoding="utf-8") as handle:
            writer = csv.writer(handle)
            writer.writerow(HEADERS[name])
            writer.writerows(records)