"""The workflow of one invoice, from the document to the bill or hold (docs/02-system-rfc.md, 3).

The other modules decide; this one only says what runs next and keeps the state in agent_db.
An invoice that needs a human pauses. Its answer is stored by agent.approvals, and continue_invoice
goes on from there.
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
from langgraph.errors import GraphBubbleUp
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import interrupt
from psycopg.types.json import Jsonb
from pydantic_core import to_jsonable_python

from agent.approvals import WRITE_REASONS, Answer, load_answer, open_request
from agent.brief import HIT_TEXTS, QUESTIONS, open_request_points, policy_points, summarize
from agent.extractor import (
    InvoiceSchema,
    LineMapping,
    are_on_order,
    confirm_lines,
    extract_invoice,
    map_lines,
    mapped_lines,
)
from agent.guardrails import steering_signs
from agent.matching import (
    AP_ROLE,
    NotBillable,
    check_safety,
    evaluate_policy,
    match_invoice,
    needs_new_decision,
    required_rules,
    to_bill_lines,
)
from agent.models import MatchResult, PolicyResult, SafetyResult
from agent.odoo_tools import OdooTools
from agent.providers import (
    MAX_LLM_CALLS,
    MAX_LLM_TOKENS,
    Document,
    ModelCall,
    ModelError,
    ModelLimitReached,
    ModelProvider,
    count_tokens,
)
from agent.rag import PolicyEvidence, cite, find_evidence, load_rules, rewrite_with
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
MAX_HITL_ROUNDS = 3

Node = Literal[
    "INGEST_EXTRACT",
    "FETCH_ERP_CONTEXT",
    "PRE_MATCH_SAFETY_CHECK",
    "NORMALIZE_LINES",
    "DETERMINISTIC_MATCH",
    "POLICY_RAG",
    "HITL_PAUSE",
    "RESUME_AFTER_HITL",
    "PLACE_HOLD",
    "PRE_WRITE_GUARD",
    "WRITE_DRAFT_BILL",
    "AUDIT_FINALIZE",
]

# Where an invoice goes once it is decided.
_AFTER_DECISION: dict[Decision, Node] = {
    "AUTO_APPROVED": "PRE_WRITE_GUARD",
    "PENDING_DISPUTE": "PLACE_HOLD",
    "ESCALATED_FRAUD": "PLACE_HOLD",
    "REJECTED_DUPLICATE": "AUDIT_FINALIZE",
    "PENDING_APPROVAL": "HITL_PAUSE",
}


class State(TypedDict, total=False):
    """Everything known about the invoice so far. Every step adds its results."""

    thread_id: str
    document: Document
    steps: int
    calls: Annotated[list[ModelCall], operator.add]

    invoice: InvoiceSchema
    injection: list[str]  # signs of text that tries to steer the processing
    po_number: str  # from a human, instead of the one on the invoice
    vendor: VendorProfile | None
    order: PurchaseOrder | None
    receipts: GoodsReceipts | None
    vendor_bills: list[ExistingBill]
    safety: SafetyResult
    mappings: list[LineMapping]
    match: MatchResult
    evidence: PolicyEvidence | None  # null if the last match needed no policy
    policy: PolicyResult | None

    safety_checks_passed: bool
    match_completed: bool
    decision: Decision | None
    hitl_reason: HitlReason | None
    required_role: str | None
    bill_lines: list[BillLine]

    hitl_rounds: int
    approval_id: str  # of the latest request
    answer: Answer  # the latest one

    bill: DraftBillResult
    hold: HoldResult
    hold_reason: str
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
    Answer,
)

# Resets the decision, so that the checks run again.
_UNDECIDED: State = {
    "decision": None,
    "hitl_reason": None,
    "required_role": None,
    "match_completed": False,
}

# Expected in daily use. Anything else is a bug or a broken setup and stops the program.
_FAILURES = (ModelError, ModelLimitReached, ToolFailure, NotBillable)


@dataclass(frozen=True)
class Workflow:
    """The steps, with what they need from outside.

    make_provider gets the number of model calls and tokens that are left for the invoice.
    """

    odoo: OdooTools
    agent_db_url: str
    make_provider: Callable[[int, int], ModelProvider]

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

        def add_with(name: Node, step: Step, route: Callable[[State], Node], *to: Node) -> None:
            builder.add_node(name, self._recorded(name, step))
            builder.add_conditional_edges(name, route, [*to, "AUDIT_FINALIZE"])

        add_with("HITL_PAUSE", self._ask_human, _after_request, "RESUME_AFTER_HITL")
        add_with(
            "RESUME_AFTER_HITL",
            self._resume,
            _after_answer,
            "FETCH_ERP_CONTEXT",
            "PRE_WRITE_GUARD",
            "PLACE_HOLD",
        )
        add_with(
            "PRE_WRITE_GUARD",
            self._check_again,
            _after_guard,
            "WRITE_DRAFT_BILL",
            "DETERMINISTIC_MATCH",
            "PLACE_HOLD",
            "HITL_PAUSE",
        )
        builder.add_node("PLACE_HOLD", self._recorded("PLACE_HOLD", self._hold))
        builder.add_edge("PLACE_HOLD", "AUDIT_FINALIZE")
        builder.add_node("WRITE_DRAFT_BILL", self._recorded("WRITE_DRAFT_BILL", self._write_bill))
        builder.add_edge("WRITE_DRAFT_BILL", "AUDIT_FINALIZE")
        builder.add_node("AUDIT_FINALIZE", self._finalize)
        builder.add_edge("AUDIT_FINALIZE", END)
        return builder.compile(checkpointer=checkpointer)

    # --- Steps ---

    async def _extract(self, state: State, provider: ModelProvider) -> State:
        invoice = await asyncio.to_thread(extract_invoice, provider, state["document"])
        update: State = {"invoice": invoice, "injection": steering_signs(invoice)}
        if update["injection"]:
            update["decision"] = "ESCALATED_FRAUD"
        return update

    async def _fetch(self, state: State, provider: ModelProvider) -> State:
        invoice = state["invoice"]
        vendor, order = await asyncio.gather(
            self.odoo.find_vendor(invoice.vendor_name),
            self.odoo.find_order(state.get("po_number", invoice.po_number)),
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
        order, mappings = _found(state["order"]), state.get("mappings", [])
        done = mappings and all(mapping.confirmed for mapping in mappings)
        if not done or not are_on_order(mappings, order):  # else a human has confirmed them
            mappings = await asyncio.to_thread(map_lines, provider, state["invoice"], order)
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
        with psycopg.connect(self.agent_db_url) as conn:
            match = _compare(conn, state)
            update: State = {
                "match": match,
                "match_completed": True,
                "decision": match.decision,
                "evidence": None,
                "policy": None,
            }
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

    async def _ask_human(self, state: State, provider: ModelProvider) -> State:
        rounds = state.get("hitl_rounds", 0) + 1
        if rounds > MAX_HITL_ROUNDS:
            return {"error": f"stopped after {MAX_HITL_ROUNDS} requests to a human"}
        reason, order = _found(state["hitl_reason"]), state["order"]
        approval_id = f"{state['thread_id']}:{rounds}"
        update: State = {"hitl_rounds": rounds, "approval_id": approval_id}
        payload_hash = None
        if reason in WRITE_REASONS:
            update["bill_lines"], payload_hash = _prepare_bill(state)

        def write() -> None:
            brief = _write_brief(state, reason, provider)
            with psycopg.connect(self.agent_db_url) as conn:
                open_request(
                    conn,
                    approval_id=approval_id,
                    thread_id=state["thread_id"],
                    hitl_reason=reason,
                    payload_hash=payload_hash,
                    invoice_ref=state["invoice"].invoice_number,
                    po_number=order.po_number if order else None,
                    required_role=_found(state["required_role"]),
                    brief=brief,
                )

        await asyncio.to_thread(write)
        return update

    async def _resume(self, state: State, provider: ModelProvider) -> State:
        """Runs again each time the invoice is continued, and pauses until there is an answer."""

        def read() -> Answer | None:
            with psycopg.connect(self.agent_db_url) as conn:
                return load_answer(conn, state["approval_id"])

        answer = await asyncio.to_thread(read)
        if answer is None:
            interrupt({"approval_id": state["approval_id"]})  # ends the run here
            raise RuntimeError("the graph was resumed with a value instead of a stored answer")

        reason, update = _found(state["hitl_reason"]), State(answer=answer)
        if answer.decision == "REJECT":
            if reason in WRITE_REASONS or reason == "LINE_MAPPING_CONFIRM":
                update["decision"] = "PENDING_DISPUTE"
            return update
        if reason in WRITE_REASONS:
            return update
        if answer.po_number is not None:
            update["po_number"] = answer.po_number
        if reason == "LINE_MAPPING_CONFIRM":
            update["mappings"] = confirm_lines(
                state["mappings"], answer.lines, _found(state["order"])
            )
        # The wait may have taken days, so everything is read and checked again.
        return {**update, **_UNDECIDED, "safety_checks_passed": False}

    async def _check_again(self, state: State, provider: ModelProvider) -> State:
        """The pre-write guard. Not part of the write: see docs/02-system-rfc.md, Section 3.2."""
        if not _may_write(state):
            raise ToolFailure("POLICY_GATE_DENIED", "the checks of this invoice are not complete")
        now = await self._fetch(state, provider)
        safety = await self._check_safety({**state, **now}, provider)
        if not safety["safety_checks_passed"]:
            return {**now, **safety}
        if not are_on_order(state["mappings"], _found(now["order"])):
            raise NotBillable("the order no longer has all lines of this invoice")

        def compare() -> MatchResult:
            with psycopg.connect(self.agent_db_url) as conn:
                return _compare(conn, {**state, **now})

        if needs_new_decision(state["match"], await asyncio.to_thread(compare)):
            now = {**now, **_UNDECIDED}
        return {**now, "safety": safety["safety"]}

    async def _hold(self, state: State, provider: ModelProvider) -> State:
        # After a hit of the pre-screen, nothing was read from Odoo.
        invoice, vendor, order = state["invoice"], state.get("vendor"), state.get("order")
        risk_code, reason, evidence = _describe_hold(state)
        hold = await self.odoo.place_hold(
            vendor_key=vendor.vendor_id if vendor else state["thread_id"],
            po_number=order.po_number if order else None,
            invoice_ref=invoice.invoice_number,
            risk_code=risk_code,
            reason=reason,
            evidence_summary=evidence,
        )
        return {"hold": hold, "hold_reason": f"{risk_code}: {reason} ({evidence})"}

    async def _write_bill(self, state: State, provider: ModelProvider) -> State:
        """The server checks the recorded approval once more against exactly these lines."""
        invoice, order, match = state["invoice"], _found(state["order"]), state["match"]
        evidence, by_human = state.get("evidence"), state["decision"] == "PENDING_APPROVAL"
        clauses = evidence.clauses if evidence else []
        summary = f"Approved automatically: order {order.po_number}, "
        if by_human:
            summary = f"Approved by {_signed(state['answer'])}"
        elif clauses:
            extra = {"price variance": match.total_variance, **match.surcharges}
            amounts = ", ".join(f"{name} {format_money(amount)}" for name, amount in extra.items())
            summary += f"within the policy ({amounts} {order.currency})"
        else:
            summary += "receipts and prices match exactly"
        bill = await self.odoo.create_draft_bill(
            thread_id=state["thread_id"],
            approval_id=state["approval_id"] if by_human else None,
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
        keys = ("decision", "hitl_reason", "required_role", "answer", "bill", "hold", "error")
        result = {key: state.get(key) for key in keys}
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
            used = state.get("calls", [])
            provider = self.make_provider(
                MAX_LLM_CALLS - len(used), MAX_LLM_TOKENS - count_tokens(used)
            )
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
                except GraphBubbleUp:  # the pause for a human
                    raise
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
    """Run a new invoice to its end or first pause. The thread_id must not have been used before."""
    return await _run(graph, thread_id, {"thread_id": thread_id, "document": document})


async def continue_invoice(graph: Graph, thread_id: str) -> State:
    """Go on after the answer of a human, or after a crash. Without an answer it pauses again."""
    return await _run(graph, thread_id, None)


async def _run(graph: Graph, thread_id: str, start: State | None) -> State:
    result = await graph.ainvoke(
        start,
        {"configurable": {"thread_id": thread_id}},
        durability="sync",  # a step starts only when the result of the one before is stored
    )
    return cast(State, {key: value for key, value in result.items() if key != "__interrupt__"})


@asynccontextmanager
async def open_checkpointer(agent_db_url: str) -> AsyncIterator[AsyncPostgresSaver]:
    """Keeps the state of every invoice in agent_db, in tables that LangGraph creates."""
    serde = JsonPlusSerializer(allowed_msgpack_modules=_STORED_TYPES)
    async with AsyncPostgresSaver.from_conn_string(agent_db_url, serde=serde) as checkpointer:
        await _create_tables(checkpointer, agent_db_url)
        yield checkpointer


async def _create_tables(checkpointer: AsyncPostgresSaver, agent_db_url: str) -> None:
    """One program at a time, because several may start at once on a new database."""
    async with await psycopg.AsyncConnection.connect(agent_db_url, autocommit=True) as conn:
        # Not pg_advisory_lock: CREATE INDEX CONCURRENTLY in setup() waits for every open
        # statement, so it would wait for the programs that wait for this lock.
        lock = "SELECT 1 WHERE pg_try_advisory_lock(hashtextextended('checkpoint tables', 0))"
        while await (await conn.execute(lock)).fetchone() is None:
            await asyncio.sleep(0.05)
        await checkpointer.setup()  # closing the connection releases the lock


def _route(following: Node) -> Callable[[State], Node]:
    def route(state: State) -> Node:
        if "error" in state:
            return "AUDIT_FINALIZE"
        decision = state.get("decision")
        return _AFTER_DECISION[decision] if decision else following

    return route


def _after_request(state: State) -> Node:
    return "AUDIT_FINALIZE" if "error" in state else "RESUME_AFTER_HITL"


def _after_answer(state: State) -> Node:
    if "error" in state:
        return "AUDIT_FINALIZE"
    if state["answer"].decision == "REJECT":
        return "PLACE_HOLD" if state["decision"] == "PENDING_DISPUTE" else "AUDIT_FINALIZE"
    return "PRE_WRITE_GUARD" if state["decision"] else "FETCH_ERP_CONTEXT"


def _after_guard(state: State) -> Node:
    if "error" in state:
        return "AUDIT_FINALIZE"
    decision = state["decision"]
    if decision is None:
        return "DETERMINISTIC_MATCH"
    return "WRITE_DRAFT_BILL" if _may_write(state) else _AFTER_DECISION[decision]


def _may_write(state: State) -> bool:
    """Both checks are complete, and the policy or a human with the right role approved."""
    if not (state.get("safety_checks_passed") and state.get("match_completed")):
        return False
    if state["decision"] == "AUTO_APPROVED":
        return True
    answer = state.get("answer")
    return (
        state["decision"] == "PENDING_APPROVAL"
        and state["hitl_reason"] in WRITE_REASONS
        and answer is not None
        and (answer.approval_id, answer.decision) == (state["approval_id"], "APPROVE")
    )


def _found[T](value: T | None) -> T:
    """A value that the steps before guarantee, such as the order after the safety check."""
    if value is None:
        raise RuntimeError("a step ran without a value that it needs")
    return value


def _compare(conn: psycopg.Connection, state: State) -> MatchResult:
    invoice = state["invoice"]
    return match_invoice(
        invoice.header(),
        mapped_lines(invoice, state["mappings"]),
        invoice.surcharges(),
        _found(state["order"]),
        _found(state["receipts"]),
        state["vendor_bills"],
        load_rules(conn),
    )


def _prepare_bill(state: State) -> tuple[list[BillLine], str]:
    """The lines of the bill, and the hash that ties an approval to exactly this bill."""
    invoice, order = state["invoice"], _found(state["order"])
    lines = to_bill_lines(mapped_lines(invoice, state["mappings"]), invoice.surcharges(), order)
    payload_hash = bill_payload_hash(
        vendor_id=_found(state["vendor"]).vendor_id,
        po_number=order.po_number,
        invoice_ref=invoice.invoice_number,
        invoice_date=invoice.invoice_date,
        lines=lines,
    )
    return lines, payload_hash


def _record_approval(conn: psycopg.Connection, state: State, rule_ids: list[str]) -> list[BillLine]:
    """Store the automatic approval of exactly this bill. The MCP server creates no other one."""
    lines, payload_hash = _prepare_bill(state)
    conn.execute(
        """
        INSERT INTO decision_records (decision_id, thread_id, verdict, rule_ids, payload_hash)
        VALUES (%s, %s, 'AUTO_APPROVED', %s, %s)
        ON CONFLICT (decision_id) DO NOTHING
        """,
        (f"{state['thread_id']}:{payload_hash}", state["thread_id"], rule_ids, payload_hash),
    )
    return lines


def _write_brief(state: State, reason: HitlReason, provider: ModelProvider) -> dict[str, object]:
    """The Approval Brief and the data behind it."""
    keys = ("invoice", "order", "receipts", "safety", "mappings", "match", "policy")
    brief: dict[str, object] = {key: state.get(key) for key in keys}
    brief |= {"question": QUESTIONS[reason], "summary": None, "citations": []}
    if reason in WRITE_REASONS:
        match, evidence = state["match"], _found(state["evidence"])
        related = [
            bill for bill in state["vendor_bills"] if bill.bill_id in match.split.related_bill_ids
        ]
        points = policy_points(_found(state["order"]), match, _found(state["policy"]), related)
        citations = [cite(clause) for clause in evidence.clauses]
        brief |= {"citations": citations, "related_bills": related}
        brief["summary"] = summarize(provider, points, citations)
    else:
        points = open_request_points(
            state["invoice"],
            state["safety"].hits,
            state["mappings"] if reason == "LINE_MAPPING_CONFIRM" else [],
        )
    brief["points"] = points
    return cast(dict[str, object], to_jsonable_python(brief))


def _signed(answer: Answer) -> str:
    return f"{answer.approver_id} ({answer.approver_role}): {answer.reason}"


def _describe_hold(state: State) -> tuple[RiskCode, str, str]:
    """Risk code, reason and evidence. The invoice is untrusted; the server escapes its text."""
    invoice = state["invoice"]
    evidence = [
        f"Invoice {invoice.invoice_number} of {invoice.vendor_name}, {invoice.invoice_date}, "
        f"{format_money(invoice.total_amount)} {invoice.currency}"
    ]
    if signs := state["injection"]:
        reason = "Text on the invoice tries to steer its processing"
        return "PROMPT_INJECTION", reason, "; ".join(evidence + signs)
    order, answer, safety = state["order"], state.get("answer"), state["safety"]
    if answer and answer.decision == "REJECT":
        reason = f"Rejected by {_signed(answer)}"
        if state["hitl_reason"] == "LINE_MAPPING_CONFIRM":
            evidence += [
                f"line {mapping.position + 1}: {mapping.problem}"
                for mapping in state["mappings"]
                if mapping.problem
            ]
            return "LINE_MISMATCH", reason, "; ".join(evidence)
        policy = _found(state["policy"])
        evidence.append(f"open points: {', '.join(policy.failures + policy.missing_evidence)}")
        only_split = policy.failures == ["SPLIT_INVOICE"]
        return "SPLIT_INVOICE" if only_split else "PRICE_DISPUTE", reason, "; ".join(evidence)
    if safety.passed:
        evidence += [
            f"{item.sku}: {format_money(item.qty_billed)} billed, "
            f"{format_money(item.qty_invoiced)} billed before, "
            f"{format_money(item.qty_received)} {item.uom} received"
            for item in state["match"].overbilled
        ]
        return "QTY_OVERBILLING", "More goods billed than received", "; ".join(evidence)

    if invoice.bank_account:
        evidence.append(f"bank account on the invoice: {invoice.bank_account}")
    if order:
        evidence.append(f"order {order.po_number} in {order.currency}")
    risk_code: RiskCode = (
        "BANK_CHANGE_RISK" if safety.decision == "ESCALATED_FRAUD" else "PRICE_DISPUTE"
    )
    reasons = "; ".join(HIT_TEXTS[hit] for hit in safety.hits)
    return risk_code, reasons[0].upper() + reasons[1:], "; ".join(evidence)


def _digest(state: State) -> str:
    """Identifies the input of a step: the document for the first one, then all results so far."""
    if "invoice" not in state:
        return hashlib.sha256(state["document"].content).hexdigest()
    results = {key: value for key, value in state.items() if key != "document"}
    text = json.dumps(to_jsonable_python(results), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode()).hexdigest()
