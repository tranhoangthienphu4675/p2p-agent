"""Runs the workflow against the live stack, with prepared answers instead of a real model."""

import asyncio
import json
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal
from itertools import chain, repeat
from typing import Any

import psycopg
from mcp import Client
from psycopg.rows import dict_row
from seed_fatura_to_odoo import MANIFEST

from agent.approvals import Answer, record_answer
from agent.graph import Graph, State, Workflow, continue_invoice, open_checkpointer, process_invoice
from agent.odoo_tools import OdooTools
from agent.providers import Document, FakeModelProvider, ModelUnavailable
from golden.models import Case, Manifest
from mcp_odoo_server.odoo_client import OdooClient
from mcp_odoo_server.reads import get_purchase_order
from mcp_odoo_server.server import build_server

CASES = Manifest.model_validate_json(MANIFEST.read_text(encoding="utf-8")).cases
CLEAN = CASES[0]
VARIANCE = next(case for case in CASES if case.scenario == "S4")
BOXES = next(case for case in CASES if case.scenario == "S2")
IMAGE = Document(b"\xff\xd8\xff the image", "image/jpeg")
SUMMARY = json.dumps({"summary": "The prices differ by 19.32 USD."})


@dataclass
class Bench:
    """Runs invoices and shows what they left behind."""

    odoo: OdooClient
    db_url: str = field(repr=False)  # contains the password
    thread_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    tools: type[OdooTools] = OdooTools
    bills: list[int] = field(default_factory=list)

    def with_graph[T](
        self, replies: list[str | ModelUnavailable], use: Callable[[Graph], Awaitable[T]]
    ) -> T:
        """A new graph with new connections, as after a restart of the program."""

        async def main() -> T:
            async with self.connect(replies) as graph:
                return await use(graph)

        return asyncio.run(main())

    @asynccontextmanager
    async def connect(self, replies: Iterable[str | ModelUnavailable]) -> AsyncIterator[Graph]:
        """After the prepared answers, the model only has summaries for the brief."""
        remaining = chain(replies, repeat(SUMMARY))
        async with (
            Client(build_server(self.odoo, self.db_url)) as client,
            open_checkpointer(self.db_url) as checkpointer,
        ):
            workflow = Workflow(
                self.tools(client),
                self.db_url,
                lambda max_calls, max_tokens: FakeModelProvider(
                    remaining, max_calls=max_calls, max_tokens=max_tokens
                ),
            )
            yield workflow.compile(checkpointer)

    def run(self, *replies: str | ModelUnavailable) -> State:
        return self.with_graph(
            list(replies), lambda graph: process_invoice(graph, self.thread_id, IMAGE)
        )

    def go_on(self, *replies: str) -> State:
        return self.with_graph(list(replies), lambda graph: continue_invoice(graph, self.thread_id))

    def answer(self, decision: str = "APPROVE", role: str = "AP", **values: Any) -> None:
        """Answer the open request of the run."""
        request = self.rows("approval_requests")[-1]
        values |= {"approval_id": request["approval_id"], "decision": decision}
        values |= {"approver_id": "kim", "approver_role": role}
        record_answer(self.db_url, request["thread_id"], Answer.model_validate(values))

    def confirm_boxes(self, pieces: int) -> State:
        """An uncertain mapping, and accounts payable says how many pieces are in a box."""
        assert BOXES.truth.po_number
        order = get_purchase_order(self.odoo, BOXES.truth.po_number)
        self.run(extraction(BOXES), mapping(self.odoo, BOXES, confidence=0.5))
        self.answer(
            lines=[
                {"position": position, "line_id": line.line_id, "po_units": f"{pieces}.00"}
                for position, line in enumerate(order.lines)
            ]
        )
        return self.go_on()  # no prepared answers: the model must not be asked again

    def enter_bill(
        self, case: Case, reference: str, price: float, days_ago: int = 0, **line: Any
    ) -> None:
        """A bill that somebody types into Odoo, dated before the invoice of the case."""
        assert case.truth.po_number
        order = get_purchase_order(self.odoo, case.truth.po_number)
        lines = [(0, 0, {"name": "By hand", "quantity": 1, "price_unit": price} | line)]
        values = {"move_type": "in_invoice", "partner_id": order.vendor_id, "ref": reference}
        day = case.truth.invoice_date - timedelta(days=days_ago)
        values |= {"invoice_date": day.isoformat(), "invoice_line_ids": lines}
        self.bills.append(self.odoo.execute("account.move", "create", values))

    def agent_bills(self) -> int:
        actions = [row["action_type"] for row in self.rows("idempotency_records")]
        return actions.count("create_draft_vendor_bill")

    def rows(self, table: str) -> list[dict[str, Any]]:
        orders = {"audit_logs": "event_id", "approval_requests": "approval_id"}
        order = orders.get(table, "created_at")
        with psycopg.connect(self.db_url, row_factory=dict_row) as conn:
            return conn.execute(f"SELECT * FROM {table} ORDER BY {order}").fetchall()

    def audit(self) -> list[dict[str, Any]]:
        return [row for row in self.rows("audit_logs") if row["thread_id"] == self.thread_id]

    def steps(self) -> list[str]:
        return [row["step_name"] for row in self.audit()]

    def clean(self) -> None:
        self.odoo.execute("account.move", "unlink", self.bills)
        for record in self.rows("idempotency_records"):
            if record["action_type"] == "create_draft_vendor_bill":
                self.odoo.execute("account.move", "unlink", [record["erp_record_id"]])
            elif record["erp_record_id"] is not None:
                note = [["note", "ilike", record["idempotency_key"]]]
                activities = self.odoo.execute("mail.activity", "search", note)
                self.odoo.execute("mail.activity", "unlink", activities)
                self.odoo.execute("mail.message", "unlink", [record["erp_record_id"]])
        with psycopg.connect(self.db_url) as conn:
            conn.execute("DELETE FROM payment_holds")
            conn.execute("DELETE FROM idempotency_records")
            conn.execute("DELETE FROM decision_records")
            conn.execute("DELETE FROM approval_requests")


def extraction(case: Case, **changes: Any) -> str:
    """The answer of a model that reads the image of the case without a mistake."""
    truth = case.truth
    values = {
        "vendor_name": truth.vendor_name,
        "invoice_number": truth.invoice_number,
        "invoice_date": truth.invoice_date.isoformat(),
        "po_number": truth.po_number,
        "currency": truth.currency,
        "lines": [
            line.model_dump(mode="json", exclude={"amount"}) | {"unit": None}
            for line in truth.lines
        ],
        "charges": [
            {"description": "Fee", "charge_type": fee.surcharge_type, "amount": str(fee.amount)}
            for fee in truth.surcharges
        ],
        "total_amount": str(truth.total_amount),
        "bank_account": truth.bank_account,
        "notes": case.notes(),
        "announces_bank_change": case.announces_bank_change(),
        "steers_processing": case.steers_processing(),
    }
    return json.dumps(values | changes)


def mapping(odoo: OdooClient, case: Case, confidence: float = 0.95) -> str:
    """The answer for boxes: how many order units are in one invoice unit."""
    assert case.truth.po_number
    order = get_purchase_order(odoo, case.truth.po_number)
    return json.dumps(
        {
            "lines": [
                {
                    "position": position,
                    "line_id": ordered.line_id,
                    "pieces_per_invoice_unit": int(ordered.qty_ordered / line.qty),
                    "pieces_per_order_unit": 1,
                    "confidence": confidence,
                }
                for position, (line, ordered) in enumerate(
                    zip(case.truth.lines, order.lines, strict=True)
                )
            ]
        }
    )


def order_case(
    number: int,
    *prices: tuple[str, str],
    department: str = "FIN",
    vendor: str = "Gate Test Supplies",
) -> Case:
    """An order of a test vendor, one piece per line, with the ordered and the billed price."""
    lines = [
        {
            "sku": f"GATE-{number}-{position}",
            "description": f"Gate test item {number}-{position}",
            "qty": "1.00",
            "unit_price": billed,
            "amount": billed,
        }
        for position, (_, billed) in enumerate(prices, start=1)
    ]
    truth = {
        "vendor_name": vendor,
        "invoice_number": f"GATE-{number}",
        "invoice_date": date(2026, 3, 20),
        "po_number": f"PO-GATE-{number}",
        "bank_account": "55501234",
        "currency": "USD",
        "lines": lines,
        "total_amount": sum((Decimal(billed) for _, billed in prices), Decimal(0)),
    }
    ordered = [{"qty": "1.00", "unit_price": price} for price, _ in prices]
    odoo = {
        "vendor_bank_accounts": ["55501234"],
        "department": department,
        "po_lines": ordered,
    }
    return Case.model_validate(
        {
            "case_id": f"case-{number}",
            "source": f"test/{number}",
            "scenario": "S1",
            "decision": "AUTO_APPROVED",  # not used: each test says what it expects
            "truth": truth,
            "odoo": odoo,
        }
    )
