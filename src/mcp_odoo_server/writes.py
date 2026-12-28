"""The two gated write tools.

Each write holds a database lock on its idempotency key from the first check until the key is
recorded, so concurrent calls with the same key run one after the other. A new bill also locks its
order, so that two invoices for the same goods run one after the other.
"""

import html
from collections import defaultdict
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date
from decimal import Decimal
from typing import Any, LiteralString

import psycopg

from agent.matching import find_overbilled
from mcp_odoo_server.errors import ToolFailure
from mcp_odoo_server.odoo_client import OdooClient, to_decimal
from mcp_odoo_server.reads import (
    find_order,
    get_purchase_order,
    list_existing_bills,
    list_goods_receipts,
)
from mcp_odoo_server.schemas import DraftBillResult, HoldResult, RiskCode
from shared.hashing import (
    ActionType,
    bill_payload_hash,
    hold_payload_hash,
    idempotency_key,
    normalize_invoice_ref,
)
from shared.types import BillLine, format_money

_AUTHORIZED: LiteralString = """
    SELECT EXISTS (
        SELECT 1 FROM decision_records
        WHERE thread_id = %(thread_id)s AND payload_hash = %(payload_hash)s
          AND verdict = 'AUTO_APPROVED'
    ) OR EXISTS (
        SELECT 1 FROM approval_requests
        WHERE approval_id = %(approval_id)s AND thread_id = %(thread_id)s
          AND payload_hash = %(payload_hash)s AND status = 'DECIDED' AND decision = 'APPROVE'
          AND hitl_reason IN ('VARIANCE_APPROVAL', 'INSUFFICIENT_POLICY_EVIDENCE')
    )
"""


def create_draft_vendor_bill(
    odoo: OdooClient,
    agent_db_url: str,
    *,
    key: str,
    thread_id: str,
    approval_id: str | None,
    po_number: str,
    vendor_id: int,
    invoice_ref: str,
    invoice_date: date,
    lines: list[BillLine],
    decision_summary: str,
    citations: list[str],
) -> DraftBillResult:
    payload_hash = bill_payload_hash(
        vendor_id=vendor_id,
        po_number=po_number,
        invoice_ref=invoice_ref,
        invoice_date=invoice_date,
        lines=lines,
    )
    action: ActionType = "create_draft_vendor_bill"
    if key != idempotency_key(vendor_id, invoice_ref, action):
        raise ToolFailure("IDEMPOTENCY_CONFLICT", "idempotency_key does not match the invoice")

    with _locked(agent_db_url, key) as conn:
        params = {
            "thread_id": thread_id,
            "approval_id": approval_id,
            "payload_hash": payload_hash,
        }
        row = conn.execute(_AUTHORIZED, params).fetchone()
        if row is None or not row[0]:
            raise ToolFailure("POLICY_GATE_DENIED", "no approval covers exactly this bill")

        recorded, bill_id = _recorded(conn, key, action, payload_hash)
        replayed = recorded
        if not recorded:
            bill_id = _find_bill(odoo, vendor_id, invoice_ref, key, payload_hash)
            replayed = bill_id is not None
            if bill_id is None:
                # Until the commit: a second bill for the order must see the quantities of this one.
                _lock(conn, f"order {po_number}")
                products = _check_order(odoo, po_number, vendor_id, lines)
                _check_quantities(odoo, po_number, lines)
                notes = [decision_summary, *(f"Policy: {citation}" for citation in citations)]
                values = {
                    "move_type": "in_invoice",
                    "partner_id": vendor_id,
                    "ref": invoice_ref,
                    "invoice_date": invoice_date.isoformat(),
                    "invoice_origin": po_number,
                    "narration": _to_html([*notes, _marker(key, payload_hash)]),
                    "invoice_line_ids": [(0, 0, _bill_line(line, products)) for line in lines],
                }
                bill_id = odoo.execute("account.move", "create", values)
            _record(conn, key, action, bill_id, payload_hash)

    bills = odoo.search_read("account.move", [["id", "=", bill_id]], ["state", "amount_total"])
    if not bills:
        raise ToolFailure("IDEMPOTENCY_CONFLICT", f"bill {bill_id} was created, then deleted")
    return DraftBillResult(
        bill_id=bills[0]["id"],
        state=bills[0]["state"],
        amount_total=to_decimal(bills[0]["amount_total"]),
        replayed=replayed,
    )


def place_payment_hold(
    odoo: OdooClient,
    agent_db_url: str,
    *,
    key: str,
    invoice_ref: str,
    risk_code: RiskCode,
    reason: str,
    evidence_summary: str,
    po_number: str | None,
) -> HoldResult:
    payload_hash = hold_payload_hash(
        po_number=po_number, invoice_ref=invoice_ref, risk_code=risk_code
    )
    action: ActionType = "place_payment_hold"
    with _locked(agent_db_url, key) as conn:
        recorded, message_id = _recorded(conn, key, action, payload_hash)
        if recorded:
            return HoldResult(erp_record_id=message_id, replayed=True)

        replayed = False
        if po_number is not None:
            order_id = find_order(odoo, po_number, ["name"])["id"]
            title = f"PAYMENT HOLD {risk_code}: invoice {invoice_ref}"
            body = _to_html([title, reason, evidence_summary, _marker(key, payload_hash)])
            message_id, replayed = _post_hold(odoo, order_id, title, body, key)
        _record(conn, key, action, message_id, payload_hash)
        conn.execute(
            """
            INSERT INTO payment_holds
                (idempotency_key, po_number, invoice_ref, risk_code, reason, evidence_summary)
            VALUES (%s, %s, %s, %s, %s, %s)
            """,
            (key, po_number, invoice_ref, risk_code, reason, evidence_summary),
        )
    return HoldResult(erp_record_id=message_id, replayed=replayed)


@contextmanager
def _locked(agent_db_url: str, key: str) -> Iterator[psycopg.Connection]:
    """One transaction that holds the lock of this key and commits at the end."""
    with psycopg.connect(agent_db_url) as conn:
        _lock(conn, key)
        yield conn


def _lock(conn: psycopg.Connection, name: str) -> None:
    conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (name,))


def _recorded(
    conn: psycopg.Connection, key: str, action: ActionType, payload_hash: str
) -> tuple[bool, int | None]:
    """Whether this write was already made, and the Odoo record it created."""
    row = conn.execute(
        """
        SELECT action_type, payload_hash, erp_record_id
        FROM idempotency_records WHERE idempotency_key = %s
        """,
        (key,),
    ).fetchone()
    if row is None:
        return False, None
    if (row[0], row[1]) != (action, payload_hash):
        raise ToolFailure("IDEMPOTENCY_CONFLICT", "this key was used with another payload")
    return True, row[2]


def _record(
    conn: psycopg.Connection,
    key: str,
    action: ActionType,
    erp_record_id: int | None,
    payload_hash: str,
) -> None:
    conn.execute(
        """
        INSERT INTO idempotency_records
            (idempotency_key, action_type, erp_record_id, payload_hash)
        VALUES (%s, %s, %s, %s)
        """,
        (key, action, erp_record_id, payload_hash),
    )


def _find_bill(
    odoo: OdooClient, vendor_id: int, invoice_ref: str, key: str, payload_hash: str
) -> int | None:
    """Our own bill whose answer was lost, if any. Any other bill for this invoice is a conflict."""
    reference = normalize_invoice_ref(invoice_ref)
    for bill in list_existing_bills(odoo, vendor_id).bills:
        text = bill.invoice_ref or ""
        if bill.state == "cancel" or not any(map(str.isalnum, text)):
            continue
        if normalize_invoice_ref(text) != reference:
            continue
        ours = [["id", "=", bill.bill_id], ["narration", "ilike", _marker(key, payload_hash)]]
        if odoo.execute("account.move", "search_count", ours):
            return bill.bill_id
        raise ToolFailure(
            "IDEMPOTENCY_CONFLICT", f"Odoo already has bill {bill.bill_id} for this invoice"
        )
    return None


def _check_order(
    odoo: OdooClient, po_number: str, vendor_id: int, lines: list[BillLine]
) -> dict[int, int]:
    """Check that the bill belongs to a confirmed order; return the product of each order line."""
    order = find_order(odoo, po_number, ["partner_id", "state"])
    if order["partner_id"][0] != vendor_id:
        raise ToolFailure(
            "POLICY_GATE_DENIED", f"vendor {vendor_id} is not the vendor of the order"
        )
    if order["state"] not in ("purchase", "done"):
        raise ToolFailure("POLICY_GATE_DENIED", f"the order is in state {order['state']!r}")
    rows = odoo.search_read(
        "purchase.order.line",
        [["order_id", "=", order["id"]], ["product_id", "!=", False]],
        ["product_id"],
    )
    products: dict[int, int] = {row["id"]: row["product_id"][0] for row in rows}
    foreign = [line.line_id for line in lines if line.line_id not in {None, *products}]
    if foreign or not lines:
        raise ToolFailure("POLICY_GATE_DENIED", f"lines that are not on the order: {foreign}")
    return products


def _check_quantities(odoo: OdooClient, po_number: str, lines: list[BillLine]) -> None:
    """Refuse to bill more than was received. The agent compared this too, but maybe days ago."""
    quantities: defaultdict[int, Decimal] = defaultdict(Decimal)
    for line in lines:
        if line.line_id is not None:
            quantities[line.line_id] += line.qty
    overbilled = find_overbilled(
        quantities, get_purchase_order(odoo, po_number), list_goods_receipts(odoo, po_number)
    )
    if overbilled:
        details = ", ".join(
            f"{item.sku}: {item.qty_billed} + {item.qty_invoiced} billed before, "
            f"{item.qty_received} received"
            for item in overbilled
        )
        raise ToolFailure("POLICY_GATE_DENIED", f"more billed than received ({details})")


def _bill_line(line: BillLine, products: dict[int, int]) -> dict[str, Any]:
    values: dict[str, Any] = {
        "name": line.description,
        "quantity": str(line.qty),
        "price_unit": format_money(line.unit_price),
        "tax_ids": [(6, 0, [])],  # Odoo would add its default purchase tax
    }
    if line.line_id is not None:
        values |= {"purchase_line_id": line.line_id, "product_id": products[line.line_id]}
    return values


def _post_hold(
    odoo: OdooClient, order_id: int, title: str, body: str, key: str
) -> tuple[int, bool]:
    """Post the note and the follow-up activity, unless a lost earlier call already did."""
    on_order = [["res_id", "=", order_id]]
    messages: list[int] = odoo.execute(
        "mail.message",
        "search",
        [["model", "=", "purchase.order"], *on_order, ["body", "ilike", key]],
    )
    message_id = (
        messages[0]
        if messages
        else odoo.execute(
            "purchase.order", "message_post", [order_id], body=body, body_is_html=True
        )
    )
    activities = [["res_model", "=", "purchase.order"], *on_order, ["note", "ilike", key]]
    if not odoo.execute("mail.activity", "search_count", activities):
        (model_id,) = odoo.execute("ir.model", "search", [["model", "=", "purchase.order"]])
        todo = [["module", "=", "mail"], ["name", "=", "mail_activity_data_todo"]]
        (activity_type,) = odoo.search_read("ir.model.data", todo, ["res_id"])
        values = {
            "res_model_id": model_id,
            "res_id": order_id,
            "activity_type_id": activity_type["res_id"],
            "summary": title,
            "note": body,
        }
        odoo.execute("mail.activity", "create", values)
    return message_id, bool(messages)


def _marker(key: str, payload_hash: str) -> str:
    return f"p2p-agent {key} {payload_hash}"


def _to_html(paragraphs: list[str]) -> str:
    """Escape every paragraph: the texts may quote an invoice, which is untrusted."""
    return "".join(f"<p>{html.escape(text)}</p>" for text in paragraphs)
