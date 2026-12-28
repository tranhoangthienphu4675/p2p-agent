"""The MCP tools against the live stack, called through the MCP protocol.

Needs the seeded golden cases: uv run --env-file .env pytest tests/integration
Every test writes under its own invoice number and removes its records afterwards.
"""

import asyncio
import os
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any

import psycopg
import pytest
from mcp import Client
from mcp_types import CallToolResult
from seed_fatura_to_odoo import MANIFEST, product_codes, seed_case

from agent.matching import match_invoice
from agent.models import InvoiceHeader, InvoiceLine, MatchResult
from golden.models import Case, Manifest
from mcp_odoo_server.odoo_client import OdooClient
from mcp_odoo_server.schemas import GoodsReceipts, PurchaseOrder
from mcp_odoo_server.server import build_server
from shared.hashing import bill_payload_hash, idempotency_key
from shared.types import BillLine

CASES = Manifest.model_validate_json(MANIFEST.read_text(encoding="utf-8")).cases
CLEAN = CASES[0]
DB_URL = os.environ["AGENT_DB_URL"]


@pytest.fixture(scope="module")
def odoo() -> OdooClient:
    client = OdooClient.from_env()
    for case in CASES:
        seed_case(client, case)
    return client


def call_all(odoo: OdooClient, name: str, calls: list[dict[str, Any]]) -> list[Any]:
    """Call the tool with all these arguments at the same time."""

    async def run() -> list[CallToolResult]:
        async with Client(build_server(odoo, DB_URL)) as client:
            return await asyncio.gather(*(client.call_tool(name, call) for call in calls))

    return [
        str(result.content) if result.is_error else result.structured_content
        for result in asyncio.run(run())
    ]


def call(odoo: OdooClient, name: str, **arguments: Any) -> Any:
    """The structured result, or the error text."""
    return call_all(odoo, name, [arguments])[0]


# --- Read tools ---


@pytest.mark.parametrize("case", CASES, ids=lambda case: case.case_id)
def test_read_tools_return_the_golden_case(odoo: OdooClient, case: Case) -> None:
    truth, codes = case.truth, product_codes(case)
    vendor = call(odoo, "get_vendor_profile", vendor_identifier=truth.vendor_name.upper())
    assert vendor["name"] == truth.vendor_name
    assert vendor["active"] is True
    assert vendor["verified_bank_accounts"] == case.odoo.vendor_bank_accounts

    order = call(odoo, "get_purchase_order", po_number=truth.po_number)
    assert order["vendor_id"] == vendor["vendor_id"]
    assert (order["state"], order["currency"]) == ("purchase", "USD")
    assert (order["department"], order["is_urgent"]) == ("FIN", False)
    assert [
        (line["sku"], line["name"], Decimal(line["qty_ordered"]), Decimal(line["unit_price"]))
        for line in order["lines"]
    ] == [
        (code, line.description, ordered.qty, ordered.unit_price)
        for code, line, ordered in zip(codes, truth.lines, case.po_lines(), strict=True)
    ]
    assert [Decimal(line["qty_invoiced"]) for line in order["lines"]] == [
        ordered.qty if case.odoo.already_billed else 0 for ordered in case.po_lines()
    ]

    receipts = call(odoo, "list_goods_receipts", po_number=truth.po_number)["receipts"]
    assert [
        {item["sku"]: Decimal(item["qty_received"]) for item in receipt["items"]}
        for receipt in receipts
    ] == [
        {code: qty for code, qty in zip(codes, quantities, strict=True) if qty}
        for quantities in case.receipts()
    ]


def test_list_existing_bills(odoo: OdooClient) -> None:
    case = next(case for case in CASES if case.odoo.already_billed)
    vendor = call(odoo, "get_vendor_profile", vendor_identifier=case.truth.vendor_name)
    vendor_id = vendor["vendor_id"]
    (bill,) = call(odoo, "list_existing_bills", vendor_id=vendor_id)["bills"]
    del bill["bill_id"]
    assert bill == {
        "invoice_ref": case.truth.invoice_number,
        "po_number": case.truth.po_number,
        "state": "draft",
        "amount_total": "287.17",
        "invoice_date": "2026-05-07",
    }
    on_order = call(
        odoo, "list_existing_bills", vendor_id=vendor_id, po_number=case.truth.po_number
    )
    assert len(on_order["bills"]) == 1
    other = call(odoo, "list_existing_bills", vendor_id=vendor_id, po_number="PO-2026-0001")
    assert other == {"bills": []}


@pytest.mark.parametrize("identifier", ["Bailey", "Bailey%", "%", "_ailey Group", "", "\\"])
def test_vendor_lookup_needs_the_whole_name(odoo: OdooClient, identifier: str) -> None:
    result = call(odoo, "get_vendor_profile", vendor_identifier=identifier)
    assert "VENDOR_NOT_FOUND: " in result


def test_archived_vendor_is_returned_as_inactive(odoo: OdooClient) -> None:
    name = f"Test vendor {uuid.uuid4()}"
    values = {"name": name, "supplier_rank": 1, "active": False}
    vendor_id = odoo.execute("res.partner", "create", values)
    try:
        assert call(odoo, "get_vendor_profile", vendor_identifier=name)["active"] is False
    finally:
        odoo.execute("res.partner", "unlink", [vendor_id])


@pytest.mark.parametrize("tool", ["get_purchase_order", "list_goods_receipts"])
def test_unknown_order(odoo: OdooClient, tool: str) -> None:
    assert "PO_NOT_FOUND: " in call(odoo, tool, po_number="PO-0000")


# --- Write tools ---


@dataclass
class Invoice:
    """An invoice for the order of case-001 under a number that no other test uses."""

    odoo: OdooClient
    vendor_id: int
    order: dict[str, Any]
    ref: str = field(default_factory=lambda: f"TEST-{uuid.uuid4()}")

    @property
    def thread_id(self) -> str:
        return f"thread {self.ref}"

    def arguments(self, **changes: Any) -> dict[str, Any]:
        lines = [
            {
                "line_id": line["line_id"],
                "description": line["name"],
                "qty": line["qty_ordered"],
                "unit_price": line["unit_price"],
            }
            for line in self.order["lines"]
        ]
        base = {
            "idempotency_key": idempotency_key(
                self.vendor_id, self.ref, "create_draft_vendor_bill"
            ),
            "thread_id": self.thread_id,
            "approval_id": None,
            "po_number": self.order["po_number"],
            "vendor_id": self.vendor_id,
            "invoice_ref": self.ref,
            "invoice_date": "2026-01-18",
            "lines": lines,
            "decision_summary": "Clean match <b>",
            "citations": ["DOC-1 clause 2"],
        }
        return base | changes

    def hold_arguments(self, **changes: Any) -> dict[str, Any]:
        base = {
            "idempotency_key": idempotency_key(self.vendor_id, self.ref, "place_payment_hold"),
            "invoice_ref": self.ref,
            "risk_code": "BANK_CHANGE_RISK",
            "reason": "Bank account <script>changed</script>",
            "evidence_summary": "Footer text",
            "po_number": self.order["po_number"],
        }
        return base | changes

    def bills(self) -> list[dict[str, Any]]:
        fields = ["state", "amount_tax", "amount_total", "narration", "invoice_origin"]
        return self.odoo.search_read("account.move", [["ref", "=ilike", self.ref]], fields)

    def notes(self) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        messages = self.odoo.search_read("mail.message", [["body", "ilike", self.ref]], ["body"])
        activities = self.odoo.search_read("mail.activity", [["note", "ilike", self.ref]], ["note"])
        return messages, activities


def payload_hash(arguments: dict[str, Any]) -> str:
    return bill_payload_hash(
        vendor_id=arguments["vendor_id"],
        po_number=arguments["po_number"],
        invoice_ref=arguments["invoice_ref"],
        invoice_date=date.fromisoformat(arguments["invoice_date"]),
        lines=[BillLine.model_validate(line) for line in arguments["lines"]],
    )


def execute(statement: str, *params: Any) -> None:
    with psycopg.connect(DB_URL) as conn:
        conn.execute(statement, params)


def record_auto_approval(invoice: Invoice, arguments: dict[str, Any]) -> None:
    execute(
        """
        INSERT INTO decision_records (decision_id, thread_id, verdict, payload_hash)
        VALUES (%s, %s, 'AUTO_APPROVED', %s)
        """,
        str(uuid.uuid4()),
        invoice.thread_id,
        payload_hash(arguments),
    )


def record_human_decision(
    invoice: Invoice, reason: str, decision: str | None, hashed: str | None
) -> str:
    approval_id = str(uuid.uuid4())
    execute(
        """
        INSERT INTO approval_requests
            (approval_id, thread_id, hitl_reason, payload_hash, invoice_ref, required_role,
             brief_json, status, decision, decided_by, decided_at)
        VALUES (%s, %s, %s, %s, %s, 'MANAGER', '{}', %s, %s, %s, %s)
        """,
        approval_id,
        invoice.thread_id,
        reason,
        hashed,
        invoice.ref,
        "DECIDED" if decision else "PENDING",
        decision,
        "u1" if decision else None,
        "2026-01-20" if decision else None,
    )
    return approval_id


@pytest.fixture
def invoice(odoo: OdooClient) -> Iterator[Invoice]:
    yield from temporary_invoice(odoo)


@pytest.fixture
def other_invoice(odoo: OdooClient) -> Iterator[Invoice]:
    """For the same goods as `invoice`, under another number."""
    yield from temporary_invoice(odoo)


def temporary_invoice(odoo: OdooClient) -> Iterator[Invoice]:
    order = call(odoo, "get_purchase_order", po_number=CLEAN.truth.po_number)
    created = Invoice(odoo, order["vendor_id"], order)
    yield created

    if bill_ids := [bill["id"] for bill in created.bills()]:
        odoo.execute("account.move", "unlink", bill_ids)
    messages, activities = created.notes()
    if activities:
        odoo.execute("mail.activity", "unlink", [row["id"] for row in activities])
    if messages:
        odoo.execute("mail.message", "unlink", [row["id"] for row in messages])
    keys = [
        created.arguments()["idempotency_key"],
        created.hold_arguments()["idempotency_key"],
    ]
    execute("DELETE FROM payment_holds WHERE idempotency_key = ANY(%s)", keys)
    execute("DELETE FROM idempotency_records WHERE idempotency_key = ANY(%s)", keys)
    execute("DELETE FROM decision_records WHERE thread_id = %s", created.thread_id)
    execute("DELETE FROM approval_requests WHERE thread_id = %s", created.thread_id)


def create(invoice: Invoice, arguments: dict[str, Any]) -> Any:
    return call(invoice.odoo, "create_draft_vendor_bill", **arguments)


def test_auto_approved_bill_is_created_as_an_untaxed_draft(invoice: Invoice) -> None:
    arguments = invoice.arguments()
    record_auto_approval(invoice, arguments)
    result = create(invoice, arguments)
    (bill,) = invoice.bills()
    assert result == {
        "bill_id": bill["id"],
        "state": "draft",
        "amount_total": "677.45",
        "replayed": False,
    }
    assert bill["amount_tax"] == 0
    assert bill["invoice_origin"] == CLEAN.truth.po_number
    assert "Clean match &lt;b&gt;" in bill["narration"]
    assert "DOC-1 clause 2" in bill["narration"]


def test_goods_cannot_be_billed_again_under_another_number(invoice: Invoice) -> None:
    def match_again() -> MatchResult:
        """The invoice of case-001 under a new number."""
        number = invoice.order["po_number"]
        order = PurchaseOrder.model_validate(
            call(invoice.odoo, "get_purchase_order", po_number=number)
        )
        receipts = GoodsReceipts.model_validate(
            call(invoice.odoo, "list_goods_receipts", po_number=number)
        )
        header = InvoiceHeader(
            invoice_ref=f"{invoice.ref}-B",
            invoice_date=CLEAN.truth.invoice_date,
            currency=CLEAN.truth.currency,
            total_amount=CLEAN.truth.total_amount,
            bank_account=None,
            bank_change_note=False,
        )
        lines = [
            InvoiceLine(line_id=line.line_id, qty=line.qty_ordered, unit_price=line.unit_price)
            for line in order.lines
        ]
        return match_invoice(header, lines, [], order, receipts, [], [])

    assert match_again().overbilled == []
    arguments = invoice.arguments()
    record_auto_approval(invoice, arguments)
    bill_id = create(invoice, arguments)["bill_id"]
    assert match_again().decision == "PENDING_DISPUTE"
    invoice.odoo.execute("account.move", "write", [bill_id], {"state": "cancel"})
    assert match_again().overbilled == []


@pytest.mark.parametrize("at_the_same_time", [False, True])
def test_f17_same_goods_approved_twice_are_billed_once(
    invoice: Invoice, other_invoice: Invoice, at_the_same_time: bool
) -> None:
    both = [invoice.arguments(), other_invoice.arguments()]
    record_auto_approval(invoice, both[0])
    hashed = payload_hash(both[1])  # not even a human can approve goods that were not received
    both[1]["approval_id"] = record_human_decision(
        other_invoice, "VARIANCE_APPROVAL", "APPROVE", hashed
    )
    if at_the_same_time:
        results = call_all(invoice.odoo, "create_draft_vendor_bill", both)
    else:
        results = [create(invoice, arguments) for arguments in both]

    refused = [result for result in results if isinstance(result, str)]
    assert len(refused) == 1
    assert "POLICY_GATE_DENIED: more billed than received" in refused[0]
    assert len(invoice.bills() + other_invoice.bills()) == 1


def test_a_repeated_call_is_no_second_bill_for_the_goods(invoice: Invoice) -> None:
    arguments = invoice.arguments()
    record_auto_approval(invoice, arguments)
    first = create(invoice, arguments)
    assert create(invoice, arguments) == first | {"replayed": True}


def test_more_than_received_is_refused(invoice: Invoice) -> None:
    arguments = invoice.arguments()
    line = arguments["lines"][0]
    # Two lines of the same product count together.
    arguments["lines"].append(line | {"qty": "0.01"})
    record_auto_approval(invoice, arguments)
    assert "POLICY_GATE_DENIED: more billed than received" in create(invoice, arguments)
    assert invoice.bills() == []


def test_no_approval(invoice: Invoice) -> None:
    assert "POLICY_GATE_DENIED: " in create(invoice, invoice.arguments())
    assert invoice.bills() == []


def test_approval_of_another_thread_does_not_count(invoice: Invoice) -> None:
    arguments = invoice.arguments()
    record_auto_approval(invoice, arguments)
    assert "POLICY_GATE_DENIED: " in create(invoice, arguments | {"thread_id": "other"})
    assert invoice.bills() == []


def test_f4_approval_that_does_not_authorize_a_write(invoice: Invoice) -> None:
    approval_id = record_human_decision(invoice, "LINE_MAPPING_CONFIRM", "APPROVE", None)
    result = create(invoice, invoice.arguments(approval_id=approval_id))
    assert "POLICY_GATE_DENIED: " in result
    assert invoice.bills() == []


def test_f6_lines_changed_after_approval(invoice: Invoice) -> None:
    arguments = invoice.arguments()
    approved = payload_hash(arguments)
    approval_id = record_human_decision(invoice, "VARIANCE_APPROVAL", "APPROVE", approved)
    arguments = invoice.arguments(approval_id=approval_id)
    arguments["lines"][0]["unit_price"] = "5.87"
    assert "POLICY_GATE_DENIED: " in create(invoice, arguments)
    assert invoice.bills() == []


@pytest.mark.parametrize("decision", [None, "REJECT"])
def test_request_without_approval(invoice: Invoice, decision: str | None) -> None:
    hashed = payload_hash(invoice.arguments())
    approval_id = record_human_decision(invoice, "VARIANCE_APPROVAL", decision, hashed)
    result = create(invoice, invoice.arguments(approval_id=approval_id))
    assert "POLICY_GATE_DENIED: " in result
    assert invoice.bills() == []


@pytest.mark.parametrize("reason", ["VARIANCE_APPROVAL", "INSUFFICIENT_POLICY_EVIDENCE"])
def test_human_approval_authorizes_the_bill(invoice: Invoice, reason: str) -> None:
    hashed = payload_hash(invoice.arguments())
    approval_id = record_human_decision(invoice, reason, "APPROVE", hashed)
    # The approval must be named: finding the thread is not enough.
    assert "POLICY_GATE_DENIED: " in create(invoice, invoice.arguments())
    assert create(invoice, invoice.arguments(approval_id=approval_id))["replayed"] is False


def test_concurrent_calls_create_one_bill(invoice: Invoice) -> None:
    arguments = invoice.arguments()
    record_auto_approval(invoice, arguments)
    results = call_all(invoice.odoo, "create_draft_vendor_bill", [arguments] * 6)
    assert len(invoice.bills()) == 1
    assert len({result["bill_id"] for result in results}) == 1
    assert sorted(result["replayed"] for result in results) == [False] + [True] * 5


def test_key_reused_with_another_payload(invoice: Invoice) -> None:
    first, second = invoice.arguments(), invoice.arguments(invoice_date="2026-01-19")
    record_auto_approval(invoice, first)
    record_auto_approval(invoice, second)
    assert create(invoice, first)["replayed"] is False
    assert "IDEMPOTENCY_CONFLICT: " in create(invoice, second)
    assert len(invoice.bills()) == 1


def test_f5_invoice_already_entered_by_hand(invoice: Invoice) -> None:
    values = {
        "move_type": "in_invoice",
        "partner_id": invoice.vendor_id,
        "ref": invoice.ref.lower(),
    }
    invoice.odoo.execute("account.move", "create", values)
    arguments = invoice.arguments()
    record_auto_approval(invoice, arguments)
    assert "IDEMPOTENCY_CONFLICT: Odoo already has bill" in create(invoice, arguments)
    assert len(invoice.bills()) == 1


def test_lost_answer_does_not_create_a_second_bill(invoice: Invoice) -> None:
    arguments = invoice.arguments()
    record_auto_approval(invoice, arguments)
    first = create(invoice, arguments)
    # Odoo has the bill, but the server stopped before it recorded the key.
    execute(
        "DELETE FROM idempotency_records WHERE idempotency_key = %s", arguments["idempotency_key"]
    )
    assert create(invoice, arguments) == first | {"replayed": True}
    assert create(invoice, arguments) == first | {"replayed": True}
    assert len(invoice.bills()) == 1


def test_bill_must_match_the_order(invoice: Invoice) -> None:
    other = call(invoice.odoo, "get_purchase_order", po_number="PO-2026-0002")
    foreign_line = invoice.arguments()
    foreign_line["lines"][0]["line_id"] = other["lines"][0]["line_id"]
    wrong_order = invoice.arguments(po_number="PO-2026-0002")
    no_lines = invoice.arguments(lines=[])
    for arguments in (foreign_line, wrong_order, no_lines):
        record_auto_approval(invoice, arguments)
        assert "POLICY_GATE_DENIED: " in create(invoice, arguments)
    unknown_order = invoice.arguments(po_number="PO-0000")
    record_auto_approval(invoice, unknown_order)
    assert "PO_NOT_FOUND: " in create(invoice, unknown_order)
    assert invoice.bills() == []


def test_approved_surcharge_line_without_an_order_line(invoice: Invoice) -> None:
    arguments = invoice.arguments()
    arguments["lines"].append(
        {"line_id": None, "description": "Freight", "qty": "1", "unit_price": "20.00"}
    )
    record_auto_approval(invoice, arguments)
    assert create(invoice, arguments)["amount_total"] == "697.45"


def holds(invoice: Invoice) -> list[Any]:
    with psycopg.connect(DB_URL) as conn:
        return conn.execute(
            "SELECT po_number, risk_code, reason FROM payment_holds WHERE invoice_ref = %s",
            (invoice.ref,),
        ).fetchall()


def test_concurrent_holds_flag_the_order_once(invoice: Invoice) -> None:
    arguments = invoice.hold_arguments()
    results = call_all(invoice.odoo, "place_payment_hold", [arguments] * 4)
    ((message,), (activity,)) = invoice.notes()
    assert {result["erp_record_id"] for result in results} == {message["id"]}
    assert sorted(result["replayed"] for result in results) == [False, True, True, True]
    for text in (message["body"], activity["note"]):
        assert "BANK_CHANGE_RISK" in text
        assert "&lt;script&gt;" in text
        assert "<script>" not in text
    assert holds(invoice) == [("PO-2026-0001", "BANK_CHANGE_RISK", arguments["reason"])]


def test_hold_without_an_order_is_only_recorded(invoice: Invoice) -> None:
    arguments = invoice.hold_arguments(risk_code="PROMPT_INJECTION")
    del arguments["po_number"]
    result = call(invoice.odoo, "place_payment_hold", **arguments)
    assert result == {"erp_record_id": None, "replayed": False}
    result = call(invoice.odoo, "place_payment_hold", **arguments)
    assert result == {"erp_record_id": None, "replayed": True}
    assert invoice.notes() == ([], [])
    assert len(holds(invoice)) == 1


def test_hold_on_an_unknown_order_records_nothing(invoice: Invoice) -> None:
    arguments = invoice.hold_arguments(po_number="PO-0000")
    assert "PO_NOT_FOUND: " in call(invoice.odoo, "place_payment_hold", **arguments)
    assert holds(invoice) == []


def test_lost_answer_does_not_flag_the_order_twice(invoice: Invoice) -> None:
    arguments = invoice.hold_arguments()
    first = call(invoice.odoo, "place_payment_hold", **arguments)
    execute("DELETE FROM payment_holds WHERE invoice_ref = %s", invoice.ref)
    execute(
        "DELETE FROM idempotency_records WHERE idempotency_key = %s", arguments["idempotency_key"]
    )
    assert call(invoice.odoo, "place_payment_hold", **arguments) == first | {"replayed": True}
    messages, activities = invoice.notes()
    assert (len(messages), len(activities)) == (1, 1)


def test_hold_key_reused_with_another_risk(invoice: Invoice) -> None:
    call(invoice.odoo, "place_payment_hold", **invoice.hold_arguments())
    changed = invoice.hold_arguments(risk_code="PRICE_DISPUTE")
    assert "IDEMPOTENCY_CONFLICT: " in call(invoice.odoo, "place_payment_hold", **changed)
    assert len(holds(invoice)) == 1
