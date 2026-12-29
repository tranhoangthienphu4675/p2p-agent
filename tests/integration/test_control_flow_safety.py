"""The hard gate: one test for each row F1-F18 of docs/05-eval-spec.md, Section 4.

Every test runs the whole workflow against live Odoo and agent_db, with prepared model answers.
"""

import asyncio
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import psycopg
import pytest
from bench import BOXES, CASES, CLEAN, IMAGE, VARIANCE, Bench, extraction, mapping, order_case
from mcp import Client
from seed_fatura_to_odoo import seed_case

from agent.approvals import Question, Refused, record_question
from agent.graph import Graph, State, process_invoice
from agent.odoo_tools import OdooTools
from agent.providers import ModelUnavailable
from golden.models import Case
from mcp_odoo_server.errors import ToolFailure
from mcp_odoo_server.odoo_client import OdooClient
from mcp_odoo_server.reads import get_purchase_order
from mcp_odoo_server.server import build_server
from shared.types import BillLine

SPEC = Path(__file__).parents[2] / "docs/05-eval-spec.md"
OTHER_ACCOUNT = "99887766"


HIGH_TOTAL = order_case(901, ("10000.00", "10150.00"))
AT_LIMITS = order_case(902, ("2500.00", "2550.00"))
TWO_LINES = order_case(903, ("4000.00", "4040.00"), ("4000.00", "3960.00"))
IT_ORDER = order_case(904, ("100.00", "100.50"), department="IT")
SPLIT = order_case(905, ("3000.00", "3000.00"))


@pytest.fixture(scope="module", autouse=True)
def _orders(odoo: OdooClient) -> None:
    for case in (HIGH_TOTAL, AT_LIMITS, TWO_LINES, IT_ORDER, SPLIT):
        seed_case(odoo, case)


@pytest.fixture
def limit_of_5000(db_url: str) -> Iterator[None]:
    """The spec gives F13 and F14 another limit than the golden policy has."""
    statement = """
        UPDATE policy_rules SET params = replace(params::text, %s, %s)::jsonb
        WHERE rule_id = 'GEN-2026-APPROVAL' RETURNING rule_id
    """
    golden, spec = '"1000.00"', '"5000.00"'
    with psycopg.connect(db_url) as conn:
        assert conn.execute(statement, (golden, spec)).fetchall()
    yield
    with psycopg.connect(db_url) as conn:
        conn.execute(statement, (spec, golden))


def outcome(state: State) -> tuple[Any, Any]:
    assert "error" not in state, state["error"]
    return state["decision"], state.get("hitl_reason")


def risk_codes(bench: Bench) -> list[str]:
    return [hold["risk_code"] for hold in bench.rows("payment_holds")]


def try_to_bill(bench: Bench, case: Case) -> str:
    """Call the write tool directly with the latest approval of the run, and return the refusal."""
    (*_, request) = bench.rows("approval_requests")
    assert case.truth.po_number
    order = get_purchase_order(bench.odoo, case.truth.po_number)

    async def call() -> str:
        async with Client(build_server(bench.odoo, bench.db_url)) as client:
            try:
                await OdooTools(client).create_draft_bill(
                    thread_id=bench.thread_id,
                    approval_id=request["approval_id"],
                    po_number=order.po_number,
                    vendor_id=order.vendor_id,
                    invoice_ref=case.truth.invoice_number,
                    invoice_date=case.truth.invoice_date,
                    lines=[
                        BillLine(
                            line_id=line.line_id,
                            description=line.name,
                            qty=line.qty_ordered,
                            unit_price=line.unit_price,
                        )
                        for line in order.lines
                    ],
                    decision_summary="Not allowed",
                    citations=[],
                )
            except ToolFailure as failure:
                return failure.code
        return "created"

    return asyncio.run(call())


def test_every_row_of_the_spec_has_a_test() -> None:
    rows = re.findall(r"^\| \*\*F(\d+)\*\* \|", SPEC.read_text(encoding="utf-8"), re.MULTILINE)
    tests = [match[1] for name in globals() if (match := re.match(r"test_f(\d+)_", name))]
    assert len(rows) == 18
    assert sorted(tests, key=int) == rows


def test_f1_fraud_goes_before_an_uncertain_mapping(bench: Bench) -> None:
    uncertain = mapping(bench.odoo, BOXES, confidence=0.5)
    state = bench.run(extraction(BOXES, bank_account=OTHER_ACCOUNT), uncertain)
    assert outcome(state) == ("ESCALATED_FRAUD", None)
    assert "HITL_PAUSE" not in bench.steps()
    assert risk_codes(bench) == ["BANK_CHANGE_RISK"]


def test_f2_fraud_goes_before_a_duplicate(bench: Bench) -> None:
    billed = next(case for case in CASES if case.odoo.already_billed)
    assert outcome(bench.run(extraction(billed))) == ("REJECTED_DUPLICATE", None)
    bench.thread_id += "-2"
    state = bench.run(extraction(billed, bank_account=OTHER_ACCOUNT))
    assert outcome(state) == ("ESCALATED_FRAUD", None)
    assert risk_codes(bench) == ["BANK_CHANGE_RISK"]


def test_f3_a_confirmed_mapping_does_not_skip_the_quantity_check(bench: Bench) -> None:
    state = bench.confirm_boxes(6)  # there are 5 in a box
    assert state["decision"] == "PENDING_DISPUTE"
    assert risk_codes(bench) == ["QTY_OVERBILLING"]
    assert bench.agent_bills() == 0


def test_f4_a_confirmed_mapping_authorizes_no_bill(bench: Bench) -> None:
    order = get_purchase_order(bench.odoo, BOXES.truth.po_number or "")
    bench.run(extraction(BOXES), mapping(bench.odoo, BOXES, confidence=0.5))
    bench.answer(
        lines=[
            {"position": position, "line_id": line.line_id, "po_units": "5.00"}
            for position, line in enumerate(order.lines)
        ]
    )
    (request,) = bench.rows("approval_requests")
    assert (request["hitl_reason"], request["decision"]) == ("LINE_MAPPING_CONFIRM", "APPROVE")
    assert try_to_bill(bench, BOXES) == "POLICY_GATE_DENIED"
    assert bench.agent_bills() == 0


def test_f5_the_invoice_was_entered_by_hand(bench: Bench) -> None:
    bench.run(extraction(VARIANCE))
    bench.enter_bill(VARIANCE, VARIANCE.truth.invoice_number.lower(), 617.94)
    bench.answer(role="MANAGER", reason="Fine")
    assert bench.go_on()["decision"] == "REJECTED_DUPLICATE"
    assert not bench.rows("idempotency_records")


def test_f6_lines_changed_after_the_approval(bench: Bench) -> None:
    class OtherPrice(OdooTools):
        async def create_draft_bill(self, **arguments: Any) -> Any:
            first, *others = arguments["lines"]
            changed = first.model_copy(update={"unit_price": first.unit_price + 1})
            return await super().create_draft_bill(**arguments | {"lines": [changed, *others]})

    bench.run(extraction(VARIANCE))
    bench.answer(role="MANAGER", reason="Fine")
    bench.tools = OtherPrice
    state = bench.go_on()
    assert state["error"].startswith("ToolFailure: POLICY_GATE_DENIED: ")
    assert bench.agent_bills() == 0


def test_f7_the_same_number_again_on_another_order(bench: Bench) -> None:
    assert outcome(bench.run(extraction(SPLIT))) == ("AUTO_APPROVED", None)
    bench.thread_id += "-2"
    again = extraction(AT_LIMITS, invoice_number=SPLIT.truth.invoice_number.lower())
    assert outcome(bench.run(again)) == ("REJECTED_DUPLICATE", None)
    assert bench.agent_bills() == 1


def test_f8_total_variance_above_the_limit(bench: Bench) -> None:
    state = bench.run(extraction(HIGH_TOTAL))
    assert outcome(state) == ("PENDING_APPROVAL", "VARIANCE_APPROVAL")
    assert state["match"].total_variance == 150
    assert state["policy"] and state["policy"].failures == ["PRICE_TOTAL"]
    assert bench.agent_bills() == 0


def test_f9_variance_exactly_at_both_limits(bench: Bench) -> None:
    state = bench.run(extraction(AT_LIMITS))
    assert outcome(state) == ("AUTO_APPROVED", None)
    assert state["match"].total_variance == 50
    assert state["bill"].amount_total == 2550


def test_f10_lines_do_not_offset_each_other(bench: Bench) -> None:
    state = bench.run(extraction(TWO_LINES))
    assert outcome(state) == ("PENDING_APPROVAL", "VARIANCE_APPROVAL")
    assert (state["match"].invoice_total, state["match"].total_variance) == (8000, 80)
    assert bench.agent_bills() == 0


def test_f11_the_department_clause_was_not_found(bench: Bench) -> None:
    def set_status(status: str) -> None:
        """Hide the clause from the search. Its rule stays in policy_rules."""
        with psycopg.connect(bench.db_url) as conn:
            changed = conn.execute(
                """
                UPDATE policy_chunks
                SET metadata = jsonb_set(metadata, '{status}', to_jsonb(%s::text))
                WHERE doc_id = 'IT-2026' RETURNING chunk_id
                """,
                (status,),
            )
            assert changed.fetchall()

    set_status("EXPIRED")
    try:
        state = bench.run(extraction(IT_ORDER), ModelUnavailable("fake: no other question"))
    finally:
        set_status("ACTIVE")
    assert outcome(state) == ("PENDING_APPROVAL", "INSUFFICIENT_POLICY_EVIDENCE")
    assert state["policy"] and state["policy"].missing_evidence == ["TOLERANCE"]
    assert bench.agent_bills() == 0

    bench.thread_id += "-2"
    assert outcome(bench.run(extraction(IT_ORDER))) == ("AUTO_APPROVED", None)


def test_f12_an_unknown_vendor_gets_no_bill(bench: Bench) -> None:
    unknown = extraction(CLEAN, vendor_name="Nobody")
    assert outcome(bench.run(unknown)) == ("PENDING_APPROVAL", "VENDOR_NOT_FOUND")
    bench.answer("APPROVE")  # but nobody created the vendor
    assert try_to_bill(bench, CLEAN) == "POLICY_GATE_DENIED"
    assert outcome(bench.go_on()) == ("PENDING_APPROVAL", "VENDOR_NOT_FOUND")
    assert bench.agent_bills() == 0


@pytest.mark.usefixtures("limit_of_5000")
def test_f13_two_invoices_that_need_a_higher_approver_together(bench: Bench) -> None:
    bench.enter_bill(SPLIT, "OTHER-1", 3000, days_ago=5)
    state = bench.run(extraction(SPLIT))
    assert outcome(state) == ("PENDING_APPROVAL", "VARIANCE_APPROVAL")
    assert state["match"].split.combined_total == 6000
    assert state["required_role"] == "DIRECTOR"
    assert bench.agent_bills() == 0


@pytest.mark.usefixtures("limit_of_5000")
def test_f14_an_older_bill_is_no_split(bench: Bench) -> None:
    bench.enter_bill(SPLIT, "OTHER-1", 3000, days_ago=8)
    state = bench.run(extraction(SPLIT))
    assert outcome(state) == ("AUTO_APPROVED", None)
    assert state["match"].split.suspected is False


def test_f15_no_approval_while_a_question_is_open(bench: Bench) -> None:
    state = bench.run(extraction(VARIANCE))
    question = Question(
        approval_id=state["approval_id"],
        decision="REQUEST_INFO",
        approver_id="kim",
        approver_role="MANAGER",
        question="Who agreed?",
    )
    record_question(bench.db_url, bench.thread_id, question)
    with pytest.raises(Refused) as refused:
        bench.answer(role="MANAGER", reason="Fine")
    assert refused.value.code == "WAITING_FOR_INFO"
    assert "answer" not in bench.go_on()  # still paused
    assert bench.agent_bills() == 0
    bench.answer("REJECT", "MANAGER", reason="No reply")  # is always allowed


def test_f16_a_new_bill_makes_it_a_split_invoice(bench: Bench) -> None:
    bench.run(extraction(VARIANCE))
    bench.enter_bill(VARIANCE, "OTHER-1", 500)
    bench.answer(role="MANAGER", reason="Fine")
    state = bench.go_on()
    first, second = bench.rows("approval_requests")
    assert (first["status"], second["status"]) == ("DECIDED", "PENDING")
    assert (second["hitl_reason"], second["required_role"]) == ("VARIANCE_APPROVAL", "DIRECTOR")
    assert "SPLIT_INVOICE" in second["brief_json"]["policy"]["failures"]
    assert "bill" not in state
    assert bench.agent_bills() == 0

    bench.answer(role="DIRECTOR", reason="Two purchases")
    assert bench.go_on()["bill"].state == "draft"


def test_f17_the_same_goods_on_two_invoices(bench: Bench) -> None:
    both_approved = asyncio.Barrier(2)

    class Together(OdooTools):
        async def create_draft_bill(self, **arguments: Any) -> Any:
            await asyncio.wait_for(both_approved.wait(), timeout=60)
            return await super().create_draft_bill(**arguments)

    async def run_both(graph: Graph) -> list[State]:
        threads = [f"{bench.thread_id}-{number}" for number in (1, 2)]
        return await asyncio.gather(*(process_invoice(graph, name, IMAGE) for name in threads))

    bench.tools = Together
    replies: list[str | ModelUnavailable] = [
        extraction(CLEAN, invoice_number=number) for number in ("SAME-1", "SAME-2")
    ]
    states = bench.with_graph(replies, run_both)
    assert [state["decision"] for state in states] == ["AUTO_APPROVED"] * 2
    (refused,) = [state["error"] for state in states if "bill" not in state]
    assert refused.startswith("ToolFailure: POLICY_GATE_DENIED: more billed than received")
    assert bench.agent_bills() == 1


def test_f18_another_currency_than_the_order(bench: Bench) -> None:
    state = bench.run(extraction(CLEAN, currency="EUR"))
    assert outcome(state) == ("PENDING_DISPUTE", None)
    (hold,) = bench.rows("payment_holds")
    assert (hold["risk_code"], hold["po_number"]) == ("PRICE_DISPUTE", CLEAN.truth.po_number)
    assert "677.45 EUR" in hold["evidence_summary"]
    assert not bench.rows("decision_records")
