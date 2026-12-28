"""The workflow of one invoice, from the document to the bill or hold (docs/02-system-rfc.md, 3).

The other modules decide; this one only says what runs next and keeps the state in agent_db.
Invoices that need a human end with PENDING_APPROVAL: the pause for the approver is not built yet.
"""

import asyncio
import hashlib
import json
import operator
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from decimal import Decimal
from time import perf_counter
from typing import Annotated, Any, Literal, Protocol, TypedDict, cast

import psycopg
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from psycopg.types.json import Jsonb
from pydantic_core import to_jsonable_python

from agent.extractor import InvoiceSchema, LineMapping, extract_invoice, map_lines, mapped_lines
from agent.matching import (
    AP_ROLE,
    NotBillable,
    check_safety,
    evaluate_policy,
    match_invoice,
    required_rules,
    to_bill_lines,
)
from agent.models import MatchResult, PolicyResult, SafetyHit, SafetyResult
from agent.odoo_tools import OdooTools
from agent.providers import (
    MAX_LLM_CALLS,
    CallLimitReached,
    Document,
    ModelCall,
    ModelError,
    ModelProvider,
)
from agent.rag import PolicyEvidence, find_evidence, load_rules, rewrite_with
from mcp_odoo_server.errors import ToolFailure
from mcp_odoo_server.schemas import (
    DraftBillResult,
    ExistingBill,
    GoodsReceipts,
    HoldResult,
    PurchaseOrder,
    RiskCode,
    VendorProfile,
)
from shared.hashing import bill_payload_hash
from shared.types import BillLine, Decision, HitlReason, format_money

MAX_GRAPH_STEPS = 20  # per invoice, without AUDIT_FINALIZE

Node = Literal[
    "INGEST_EXTRACT",
    "FETCH_ERP_CONTEXT",
    "PRE_MATCH_SAFETY_CHECK",
    "NORMALIZE_LINES",
    "DETERMINISTIC_MATCH",
    "POLICY_RAG",
    "PLACE_HOLD",
    "WRITE_DRAFT_BILL",
    "AUDIT_FINALIZE",
]

# Where an invoice goes once it is decided.
_AFTER_DECISION: dict[Decision, Node] = {
    "AUTO_APPROVED": "WRITE_DRAFT_BILL",
    "PENDING_DISPUTE": "PLACE_HOLD",
    "ESCALATED_FRAUD": "PLACE_HOLD",
    "REJECTED_DUPLICATE": "AUDIT_FINALIZE",
    "PENDING_APPROVAL": "AUDIT_FINALIZE",
}

_HIT_TEXTS: dict[SafetyHit, str] = {
    "BANK_CHANGE_NOTE": "the invoice announces new payment details",
    "BANK_MISMATCH": "the bank account on the invoice is not a verified account of the vendor",
    "VENDOR_MISMATCH": "the order belongs to another vendor",
    "DUPLICATE_INVOICE": "Odoo already has a bill for this invoice",
    "VENDOR_NOT_FOUND": "the vendor is not in Odoo",
    "VENDOR_INACTIVE": "the vendor is archived in Odoo",
    "MISSING_PO": "there is no such order in Odoo",
    "CURRENCY_MISMATCH": "the invoice and the order have different currencies",
}


class State(TypedDict, total=False):
    """Everything known about the invoice so far. Every step adds its results."""

    thread_id: str
    document: Document
    steps: int
    calls: Annotated[list[ModelCall], operator.add]

    invoice: InvoiceSchema
    vendor: VendorProfile | None
    order: PurchaseOrder | None
    receipts: GoodsReceipts | None
    vendor_bills: list[ExistingBill]
    safety: SafetyResult
    mappings: list[LineMapping]
    match: MatchResult
    evidence: PolicyEvidence
    policy: PolicyResult

    safety_checks_passed: bool
    match_completed: bool
    decision: Decision | None
    hitl_reason: HitlReason | None
    required_role: str | None
    bill_lines: list[BillLine]

    bill: DraftBillResult
    hold: HoldResult
    error: str  # an expected failure: a human has to look at the run


Graph = CompiledStateGraph[State, None, State, State]
Step = Callable[[State, ModelProvider], Awaitable[State]]


class _NodeFunction(Protocol):
    """LangGraph wants a parameter with this name."""

    def __call__(self, state: State) -> Awaitable[State]: ...


# Only these classes may be created again from a stored checkpoint.
_STORED_TYPES = (
    Document,
    ModelCall,
    InvoiceSchema,
    VendorProfile,
    PurchaseOrder,
    GoodsReceipts,
    ExistingBill,
    SafetyResult,
    LineMapping,
    MatchResult,
    PolicyEvidence,
    PolicyResult,
    BillLine,
    DraftBillResult,
    HoldResult,
)

# Expected in daily use. Anything else is a bug or a broken setup and stops the program.
_FAILURES = (ModelError, CallLimitReached, ToolFailure, NotBillable)


@dataclass(frozen=True)
class Workflow:
    """The steps, with what they need from outside. make_provider gets the number of calls left."""

    odoo: OdooTools
    agent_db_url: str
    make_provider: Callable[[int], ModelProvider]

    def compile(self, checkpointer: BaseCheckpointSaver[Any]) -> Graph:
        builder = StateGraph(State)

        def add(name: Node, step: Step, following: Node) -> None:
            """After the step, an undecided invoice goes to `following`."""
            builder.add_node(name, self._recorded(name, step))
            targets = {following, "AUDIT_FINALIZE", *_AFTER_DECISION.values()}
            builder.add_conditional_edges(name, _route(following), sorted(targets))

        builder.add_edge(START, "INGEST_EXTRACT")
        add("INGEST_EXTRACT", self._extract, "FETCH_ERP_CONTEXT")
        add("FETCH_ERP_CONTEXT", self._fetch, "PRE_MATCH_SAFETY_CHECK")
        add("PRE_MATCH_SAFETY_CHECK", self._check_safety, "NORMALIZE_LINES")
        add("NORMALIZE_LINES", self._map_lines, "DETERMINISTIC_MATCH")
        add("DETERMINISTIC_MATCH", self._match, "POLICY_RAG")
        add("POLICY_RAG", self._apply_policy, "AUDIT_FINALIZE")
        builder.add_node("PLACE_HOLD", self._recorded("PLACE_HOLD", self._hold))
        builder.add_edge("PLACE_HOLD", "AUDIT_FINALIZE")
        builder.add_node("WRITE_DRAFT_BILL", self._recorded("WRITE_DRAFT_BILL", self._write_bill))
        builder.add_edge("WRITE_DRAFT_BILL", "AUDIT_FINALIZE")
        builder.add_node("AUDIT_FINALIZE", self._finalize)
        builder.add_edge("AUDIT_FINALIZE", END)
        return builder.compile(checkpointer=checkpointer)

    # --- Steps ---

    async def _extract(self, state: State, provider: ModelProvider) -> State:
        return {"invoice": await asyncio.to_thread(extract_invoice, provider, state["document"])}

    async def _fetch(self, state: State, provider: ModelProvider) -> State:
        invoice = state["invoice"]
        vendor, order = await asyncio.gather(
            self.odoo.find_vendor(invoice.vendor_name), self.odoo.find_order(invoice.po_number)
        )
        return {
            "vendor": vendor,
            "order": order,
            "vendor_bills": await self.odoo.list_bills(vendor.vendor_id) if vendor else [],
            "receipts": await self.odoo.list_receipts(order.po_number) if order else None,
        }

    async def _check_safety(self, state: State, provider: ModelProvider) -> State:
        safety = check_safety(
            state["invoice"].header(), state["vendor"], state["order"], state["vendor_bills"]
        )
        return {
            "safety": safety,
            "safety_checks_passed": safety.passed,
            "decision": safety.decision,
            "hitl_reason": safety.hitl_reason,
            "required_role": AP_ROLE if safety.hitl_reason else None,
        }

    async def _map_lines(self, state: State, provider: ModelProvider) -> State:
        mappings = await asyncio.to_thread(
            map_lines, provider, state["invoice"], _found(state["order"])
        )
        if all(mapping.confirmed for mapping in mappings):
            return {"mappings": mappings}
        return {
            "mappings": mappings,
            "decision": "PENDING_APPROVAL",
            "hitl_reason": "LINE_MAPPING_CONFIRM",
            "required_role": AP_ROLE,
        }

    async def _match(self, state: State, provider: ModelProvider) -> State:
        return await asyncio.to_thread(self._match_now, state)

    def _match_now(self, state: State) -> State:
        invoice = state["invoice"]
        with psycopg.connect(self.agent_db_url) as conn:
            match = match_invoice(
                invoice.header(),
                mapped_lines(invoice, state["mappings"]),
                invoice.surcharges(),
                _found(state["order"]),
                _found(state["receipts"]),
                state["vendor_bills"],
                load_rules(conn),
            )
            update: State = {"match": match, "match_completed": True, "decision": match.decision}
            if match.decision == "AUTO_APPROVED":
                update["bill_lines"] = _record_approval(conn, state, rule_ids=[])
        return update

    async def _apply_policy(self, state: State, provider: ModelProvider) -> State:
        return await asyncio.to_thread(self._apply_policy_now, state, provider)

    def _apply_policy_now(self, state: State, provider: ModelProvider) -> State:
        match, order = state["match"], _found(state["order"])
        invoice_date = state["invoice"].invoice_date
        with psycopg.connect(self.agent_db_url) as conn:
            rules = load_rules(conn)
            evidence = find_evidence(
                conn,
                required_rules(match, order, invoice_date, rules),
                order.department,
                invoice_date,
                rewrite_with(provider),
            )
            policy = evaluate_policy(match, order, invoice_date, rules, evidence.context)
            update: State = {
                "evidence": evidence,
                "policy": policy,
                "decision": policy.decision,
                "hitl_reason": policy.hitl_reason,
                "required_role": policy.required_role,
            }
            if policy.decision == "AUTO_APPROVED":
                update["bill_lines"] = _record_approval(conn, state, policy.rule_ids)
        return update

    async def _hold(self, state: State, provider: ModelProvider) -> State:
        invoice, vendor, order = state["invoice"], state["vendor"], state["order"]
        risk_code, reason, evidence = _describe_hold(state)
        hold = await self.odoo.place_hold(
            vendor_key=vendor.vendor_id if vendor else state["thread_id"],
            po_number=order.po_number if order else None,
            invoice_ref=invoice.invoice_number,
            risk_code=risk_code,
            reason=reason,
            evidence_summary=evidence,
        )
        return {"hold": hold}

    async def _write_bill(self, state: State, provider: ModelProvider) -> State:
        """The server checks the recorded approval once more against exactly these lines."""
        checked = state.get("safety_checks_passed") and state.get("match_completed")
        if not checked or state.get("decision") != "AUTO_APPROVED":
            raise ToolFailure("POLICY_GATE_DENIED", "the checks of this invoice are not complete")
        invoice, order, match = state["invoice"], _found(state["order"]), state["match"]
        clauses = state["evidence"].clauses if "evidence" in state else []
        summary = f"Approved automatically: order {order.po_number}, "
        if clauses:
            extra = {"price variance": match.total_variance, **match.surcharges}
            amounts = ", ".join(f"{name} {format_money(amount)}" for name, amount in extra.items())
            summary += f"within the policy ({amounts} {order.currency})"
        else:
            summary += "receipts and prices match exactly"
        bill = await self.odoo.create_draft_bill(
            thread_id=state["thread_id"],
            approval_id=None,
            po_number=order.po_number,
            vendor_id=_found(state["vendor"]).vendor_id,
            invoice_ref=invoice.invoice_number,
            invoice_date=invoice.invoice_date,
            lines=state["bill_lines"],
            decision_summary=summary,
            citations=[f"{item.doc_id} {item.clause_id}: {item.content}" for item in clauses],
        )
        return {"bill": bill}

    async def _finalize(self, state: State) -> State:
        calls = state.get("calls", [])
        result = {
            key: state.get(key)
            for key in ("decision", "hitl_reason", "required_role", "bill", "hold", "error")
        }
        totals = {
            "steps": state["steps"],
            "model_calls": len(calls),
            "cost_usd": sum((call.cost_usd for call in calls), Decimal(0)),
        }
        await self._audit("AUDIT_FINALIZE", state, result | totals)
        return {}

    # --- Audit ---

    def _recorded(self, name: Node, step: Step) -> _NodeFunction:
        """Count the step, turn an expected failure into `error`, and write the audit row."""

        async def run(state: State) -> State:
            steps = state.get("steps", 0) + 1
            provider = self.make_provider(MAX_LLM_CALLS - len(state.get("calls", [])))
            start = perf_counter()

            async def audit(result: Mapping[str, object]) -> None:
                latency_ms = round((perf_counter() - start) * 1000)
                await self._audit(name, state, result, provider.calls, latency_ms)

            update: State
            if steps > MAX_GRAPH_STEPS:
                update = {"error": f"stopped after {MAX_GRAPH_STEPS} steps"}
            else:
                try:
                    update = await step(state, provider)
                except _FAILURES as failure:
                    update = {"error": f"{type(failure).__name__}: {failure}"}
                except Exception as failure:
                    await audit({"crash": repr(failure)})
                    raise
            await audit(update)
            return {**update, "steps": steps, "calls": provider.calls}

        return run

    async def _audit(
        self,
        name: Node,
        state: State,
        result: Mapping[str, object],
        calls: Sequence[ModelCall] = (),
        latency_ms: int | None = None,
    ) -> None:
        def write() -> None:
            with psycopg.connect(self.agent_db_url) as conn:
                conn.execute(
                    """
                    INSERT INTO audit_logs (thread_id, step_name, actor, input_digest, output_json,
                                            tokens_in, tokens_out, latency_ms)
                    VALUES (%s, %s, 'agent', %s, %s, %s, %s, %s)
                    """,
                    (
                        state["thread_id"],
                        name,
                        _digest(state),
                        Jsonb(to_jsonable_python({**result, "calls": calls})),
                        sum(call.tokens_in for call in calls),
                        sum(call.tokens_out for call in calls),
                        latency_ms,
                    ),
                )

        await asyncio.to_thread(write)


async def process_invoice(graph: Graph, thread_id: str, document: Document) -> State:
    """Run a new invoice to its end. The thread_id must not have been used before."""
    result = await graph.ainvoke(
        {"thread_id": thread_id, "document": document},
        {"configurable": {"thread_id": thread_id}},
        durability="sync",  # a step starts only when the result of the one before is stored
    )
    return cast(State, result)


@asynccontextmanager
async def open_checkpointer(agent_db_url: str) -> AsyncIterator[AsyncPostgresSaver]:
    """Keeps the state of every invoice in agent_db, in tables that LangGraph creates."""
    serde = JsonPlusSerializer(allowed_msgpack_modules=_STORED_TYPES)
    async with AsyncPostgresSaver.from_conn_string(agent_db_url, serde=serde) as checkpointer:
        await checkpointer.setup()
        yield checkpointer


def _route(following: Node) -> Callable[[State], Node]:
    def route(state: State) -> Node:
        if "error" in state:
            return "AUDIT_FINALIZE"
        decision = state.get("decision")
        return _AFTER_DECISION[decision] if decision else following

    return route


def _found[T](value: T | None) -> T:
    """A value that the safety check guarantees: without vendor or order, no later step runs."""
    if value is None:
        raise RuntimeError("the safety check let an invoice without vendor or order pass")
    return value


def _record_approval(conn: psycopg.Connection, state: State, rule_ids: list[str]) -> list[BillLine]:
    """Store the automatic approval of exactly this bill. The MCP server creates no other one."""
    invoice, order = state["invoice"], _found(state["order"])
    lines = to_bill_lines(mapped_lines(invoice, state["mappings"]), invoice.surcharges(), order)
    payload_hash = bill_payload_hash(
        vendor_id=_found(state["vendor"]).vendor_id,
        po_number=order.po_number,
        invoice_ref=invoice.invoice_number,
        invoice_date=invoice.invoice_date,
        lines=lines,
    )
    conn.execute(
        """
        INSERT INTO decision_records (decision_id, thread_id, verdict, rule_ids, payload_hash)
        VALUES (%s, %s, 'AUTO_APPROVED', %s, %s)
        ON CONFLICT (decision_id) DO NOTHING
        """,
        (f"{state['thread_id']}:{payload_hash}", state["thread_id"], rule_ids, payload_hash),
    )
    return lines


def _describe_hold(state: State) -> tuple[RiskCode, str, str]:
    """Risk code, reason and evidence. The invoice is untrusted; the server escapes its text."""
    invoice, order = state["invoice"], state["order"]
    evidence = [
        f"Invoice {invoice.invoice_number} of {invoice.vendor_name}, {invoice.invoice_date}, "
        f"{format_money(invoice.total_amount)} {invoice.currency}"
    ]
    if "match" in state:
        evidence += [
            f"{item.sku}: {format_money(item.qty_billed)} billed, "
            f"{format_money(item.qty_invoiced)} billed before, "
            f"{format_money(item.qty_received)} {item.uom} received"
            for item in state["match"].overbilled
        ]
        return "QTY_OVERBILLING", "More goods billed than received", "; ".join(evidence)

    safety = state["safety"]
    if invoice.bank_account:
        evidence.append(f"bank account on the invoice: {invoice.bank_account}")
    if order:
        evidence.append(f"order {order.po_number} in {order.currency}")
    risk_code: RiskCode = (
        "BANK_CHANGE_RISK" if safety.decision == "ESCALATED_FRAUD" else "PRICE_DISPUTE"
    )
    reasons = "; ".join(_HIT_TEXTS[hit] for hit in safety.hits)
    return risk_code, reasons[0].upper() + reasons[1:], "; ".join(evidence)


def _digest(state: State) -> str:
    """Identifies the input of a step: the document for the first one, then all results so far."""
    if "invoice" not in state:
        return hashlib.sha256(state["document"].content).hexdigest()
    results = {key: value for key, value in state.items() if key != "document"}
    text = json.dumps(to_jsonable_python(results), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode()).hexdigest()
