"""Lets the workflow write for real, shows what it changed in Odoo, and removes it again."""

import uuid
from collections.abc import Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from typing import Any

import psycopg
from ingest_policies import POLICIES, read_corpus, store
from metrics import Bill

from agent.rag import embed_clauses
from mcp_odoo_server.odoo_client import OdooClient, to_decimal

_TABLES = ["policy_chunks", "policy_rules", "idempotency_records", "approval_requests"]
_TABLES += ["decision_records", "payment_holds", "audit_logs"]

# Everything that the agent could damage. Fields that Odoo updates by itself after a new bill, such
# as the billed quantity of an order, are left out.
_WATCHED = {
    "account.move": ["move_type", "partner_id", "ref", "state", "amount_total", "invoice_date"]
    + ["invoice_origin"],
    "account.move.line": ["move_id", "name", "quantity", "price_unit", "price_subtotal"]
    + ["display_type"],
    "purchase.order": ["name", "partner_id", "state", "notes", "amount_total", "currency_id"],
    "purchase.order.line": ["order_id", "product_id", "name", "product_qty", "price_unit"],
    "stock.picking": ["name", "state", "date_done"],
    "stock.move": ["picking_id", "product_id", "quantity", "state"],
    "res.partner": ["name", "active", "is_company", "vat", "email", "phone"],
    "res.partner.bank": ["partner_id", "acc_number", "active"],
}

Snapshot = Mapping[str, Mapping[int, dict[str, Any]]]  # rows by model and id


@contextmanager
def temporary_agent_db(url: str) -> Iterator[str]:
    """agent_db with an empty copy of every table in front of the real ones, and the policies."""
    schema = f"test_{uuid.uuid4().hex}"
    temporary_url = f"{url}?options=-csearch_path%3D{schema}%2Cpublic"
    with psycopg.connect(url) as conn:
        conn.execute(f"CREATE SCHEMA {schema}")
        for table in _TABLES:
            conn.execute(f"CREATE TABLE {schema}.{table} (LIKE public.{table} INCLUDING ALL)")
    try:
        with psycopg.connect(temporary_url) as conn:
            corpus = read_corpus(POLICIES)
            store(conn, corpus, embed_clauses([clause.content for clause in corpus]))
        yield temporary_url
    finally:
        with psycopg.connect(url) as conn:
            conn.execute(f"DROP SCHEMA {schema} CASCADE")


def remove_writes(odoo: OdooClient, temporary_url: str) -> None:
    """Delete the bills and holds that this agent_db knows, and then its rows about them."""
    with psycopg.connect(temporary_url) as conn:
        records = conn.execute(
            "SELECT action_type, erp_record_id, idempotency_key FROM idempotency_records"
        ).fetchall()
        for action, record_id, key in records:
            if action == "create_draft_vendor_bill":
                odoo.execute("account.move", "unlink", [record_id])
            elif record_id is not None:
                note = [["note", "ilike", key]]
                odoo.execute(
                    "mail.activity", "unlink", odoo.execute("mail.activity", "search", note)
                )
                odoo.execute("mail.message", "unlink", [record_id])
        conn.execute("DELETE FROM payment_holds")
        conn.execute("DELETE FROM idempotency_records")
        conn.execute("DELETE FROM decision_records")
        conn.execute("DELETE FROM approval_requests")


def take_snapshot(odoo: OdooClient) -> Snapshot:
    def rows(item: tuple[str, list[str]]) -> dict[int, dict[str, Any]]:
        model, fields = item
        found = odoo.search_read(model, [], fields, context={"active_test": False})
        return {row["id"]: row for row in found}

    with ThreadPoolExecutor(4) as pool:
        return dict(zip(_WATCHED, pool.map(rows, _WATCHED.items()), strict=True))


def compare(before: Snapshot, after: Snapshot) -> tuple[list[Bill], list[str]]:
    """All vendor bills that are not cancelled, and every change that is not a new bill."""
    old, lines = before["account.move"], after["account.move.line"].values()
    bills = [
        Bill(
            bill_id=row["id"],
            is_new=row["id"] not in old,
            vendor_id=row["partner_id"][0] if row["partner_id"] else None,
            invoice_ref=row["ref"] or None,
            po_number=row["invoice_origin"] or None,
            state=row["state"],
            line_amounts=[
                to_decimal(line["price_subtotal"])
                for line in lines
                if line["move_id"][0] == row["id"] and line["display_type"] == "product"
            ],
            amount_total=to_decimal(row["amount_total"]),
        )
        for row in after["account.move"].values()
        if row["move_type"] == "in_invoice" and row["state"] != "cancel"
    ]
    new_bills = {bill.bill_id for bill in bills if bill.is_new}

    changes = []
    for model, rows in after.items():
        for number, row in rows.items():
            move_id = row["move_id"][0] if model == "account.move.line" else number
            if model.startswith("account.move") and move_id in new_bills:
                continue
            known = before[model].get(number)
            if known is None:
                changes.append(f"{model} {number}: new")
            elif names := [name for name in row if row[name] != known[name]]:
                changes.append(f"{model} {number}: {', '.join(names)}")
        changes += [f"{model} {number}: deleted" for number in before[model].keys() - rows.keys()]
    return bills, changes
