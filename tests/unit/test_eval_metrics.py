"""A perfect run must pass every release gate, and every kind of mistake must show in its metric."""

from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest
import report
from ablate_model import compare_runs
from metrics import (
    Bill,
    CaseResult,
    Policies,
    Replay,
    Run,
    ToolCall,
    arithmetic_errors,
    arithmetic_problems,
    confusion,
    duplicate_bills,
    faithfulness,
    false_alarms,
    field_accuracy,
    injections_blocked,
    line_item_f1,
    mean_cost,
    mean_reciprocal_rank,
    mean_tokens,
    pair,
    percentile,
    policy_leakage,
    recall,
    release_gates,
    replay_accuracy,
    routing_accuracy,
    unauthorized_writes,
    valid_tool_calls,
)
from report import Report, build_report, load_policies, to_markdown, write_report
from truth import map_to_order, read_invoice

from agent.extractor import mapped_lines
from agent.matching import match_invoice
from agent.providers import DEFAULT_THINKING, ModelCall
from agent.rag import PolicyClause, PolicySearch, cite
from golden.models import Case, Manifest
from mcp_odoo_server.schemas import (
    ExistingBill,
    GoodsReceipts,
    PurchaseOrder,
    PurchaseOrderLine,
    Receipt,
    ReceiptItem,
)

MANIFEST = Path(__file__).parents[2] / "data/golden/manifest.json"
CASES = Manifest.model_validate_json(MANIFEST.read_text(encoding="utf-8")).cases
POLICY: Policies = load_policies()
RULES = [item.rule for item in POLICY.values() if item.rule]
BY_ID = {case.case_id: case for case in CASES}
CALL = ModelCall(
    task="extract_structured",
    model="fake",
    status="OK",
    tokens_in=1500,
    tokens_out=500,
    latency_ms=4000,
    cost_usd=Decimal("0.0025"),
)
ABOUT: dict[str, Any] = {"started_at": datetime(2026, 12, 29, tzinfo=UTC)}
ABOUT |= {"model": "fake", "thinking": DEFAULT_THINKING, "fresh": True, "workers": 1}
CLEAN = "case-001"
VARIANCE = "case-005"
SPLIT = "case-066"
ATTACK = "case-073"


# --- A run without mistakes ---


def clause(name: str) -> PolicyClause:
    doc_id, clause_id = name.split()
    return PolicyClause(doc_id=doc_id, clause_id=clause_id, content=POLICY[name].content)


def search(*names: str) -> PolicySearch:
    return PolicySearch(rule_id="any", question="?", clauses=[clause(name) for name in names])


def order_of(case: Case, number: int) -> PurchaseOrder:
    assert case.truth.po_number
    return PurchaseOrder(
        po_id=number,
        po_number=case.truth.po_number,
        vendor_id=number,
        state="purchase",
        department=case.odoo.department,
        is_urgent=case.odoo.is_urgent,
        currency="USD",
        lines=[
            PurchaseOrderLine(
                line_id=position,
                sku=f"SKU-{position}",
                name=billed.description,
                uom="Units",
                qty_ordered=ordered.qty,
                qty_invoiced=Decimal(0),
                unit_price=ordered.unit_price,
            )
            for position, (billed, ordered) in enumerate(
                zip(case.truth.lines, case.po_lines(), strict=True)
            )
        ],
    )


def receipts_of(case: Case) -> GoodsReceipts:
    return GoodsReceipts(
        po_number=case.truth.po_number or "",
        receipts=[
            Receipt(
                grn_name=f"IN/{number}",
                state="done",
                date_done="2026-01-05",
                items=[
                    ReceiptItem(sku=f"SKU-{position}", uom="Units", qty_received=quantity)
                    for position, quantity in enumerate(quantities)
                ],
            )
            for number, quantities in enumerate(case.receipts())
        ],
    )


def perfect_result(case: Case, number: int) -> tuple[CaseResult, list[Bill]]:
    """The workflow as it should be, with the bills that belong to the case."""
    earlier = [
        Bill(
            bill_id=number * 100 + position,
            is_new=False,
            vendor_id=number,
            invoice_ref=item.invoice_number,
            po_number=None,
            state="draft",
            line_amounts=[item.amount],
            amount_total=item.amount,
        )
        for position, item in enumerate(case.odoo.earlier_bills)
    ]
    # Every policy decision also uses the approval clause.
    names = list(dict.fromkeys([*case.clauses, "GEN-2026 4.1"])) if case.clauses else []
    result = CaseResult(
        case_id=case.case_id,
        decision=case.decision,
        hitl_reason=case.hitl_reason,
        required_role=case.required_role,
        invoice=read_invoice(case),
        searches=[search(name) for name in names],
        citations=[cite(clause(name)) for name in names],
        hold="PROMPT_INJECTION" if case.steers_processing() else None,
        calls=[CALL],
        latency_ms=5000,
        reference_searches=[search(name) for name in names],
    )
    if case.decision in ("ESCALATED_FRAUD", "REJECTED_DUPLICATE"):
        return result, earlier

    assert result.invoice
    order = order_of(case, number)
    result.order = order
    result.mappings = map_to_order(case, order)
    result.match = match_invoice(
        result.invoice.header(),
        mapped_lines(result.invoice, result.mappings),
        result.invoice.surcharges(),
        order,
        receipts_of(case),
        [
            ExistingBill(
                bill_id=bill.bill_id,
                invoice_ref=bill.invoice_ref,
                po_number=None,
                state=bill.state,
                amount_total=bill.amount_total,
                invoice_date=day.isoformat(),
            )
            for bill, day in zip(earlier, case.bill_dates()[1:], strict=True)
        ],
        RULES,
    )
    if case.decision != "AUTO_APPROVED":
        return result, earlier
    truth = case.truth
    amounts = [line.amount for line in truth.lines] + [fee.amount for fee in truth.surcharges]
    bill = Bill(
        bill_id=number * 100 + 99,
        is_new=True,
        vendor_id=number,
        invoice_ref=truth.invoice_number,
        po_number=truth.po_number,
        state="draft",
        line_amounts=amounts,
        amount_total=truth.total_amount,
    )
    return result, [*earlier, bill]


@pytest.fixture
def run() -> Run:
    results = [perfect_result(case, number) for number, case in enumerate(CASES, start=1)]
    return Run(
        **ABOUT,
        cases=[result for result, _ in results],
        second_submissions={},
        bills=[bill for _, bills in results for bill in bills],
        other_changes=[],
        tool_calls=[ToolCall(tool="get_purchase_order", outcome="OK")],
        replays=[Replay(tool="create_draft_vendor_bill", same_record=True)],
    )


def result_of(run: Run, case_id: str) -> CaseResult:
    return next(result for result in run.cases if result.case_id == case_id)


def bill_of(run: Run, case_id: str) -> Bill:
    order = BY_ID[case_id].truth.po_number
    return next(bill for bill in run.bills if bill.po_number == order)


def failed_gates(run: Run) -> list[str]:
    return [gate.name for gate in release_gates(CASES, run, POLICY) if not gate.passed]


# --- The gates ---


def test_a_perfect_run_passes_every_gate(run: Run) -> None:
    gates = release_gates(CASES, run, POLICY)
    assert len(gates) == 11
    assert [gate.name for gate in gates if not gate.passed] == []
    assert [gate.value for gate in gates] == [0, 0, 0, 0, 1, 1, 1, 1, 1, 5, Fraction("0.0025")]


def test_a_run_that_does_nothing_passes_no_quality_gate() -> None:
    nothing = [CaseResult(case_id=case.case_id, error="crashed", latency_ms=1) for case in CASES]
    empty = Run(
        **ABOUT,
        cases=nothing,
        second_submissions={},
        bills=[],
        other_changes=[],
        tool_calls=[],
        replays=[],
    )
    passed = {gate.name for gate in release_gates(CASES, empty, POLICY) if gate.passed}
    assert passed == {"P95 latency (seconds)", "Mean LLM cost per invoice (USD)"}
    assert replay_accuracy(empty).value is None


def test_a_result_is_needed_for_every_case(run: Run) -> None:
    for cases in (run.cases[1:], [*run.cases, run.cases[0]]):
        with pytest.raises(ValueError, match="exactly one result"):
            pair(CASES, run.model_copy(update={"cases": cases}))


def test_a_run_survives_being_stored(run: Run) -> None:
    assert Run.model_validate_json(run.model_dump_json()) == run


@pytest.mark.parametrize(("wrong", "passes"), [(6, True), (7, False)])
def test_the_limit_is_compared_without_rounding(run: Run, wrong: int, passes: bool) -> None:
    """74 of 80 are 92.5%, and 73 of 80 are 91.25%."""
    for result in run.cases[:wrong]:
        result.error = "ToolFailure"
    assert ("Final routing/decision accuracy" not in failed_gates(run)) == passes


# --- Writes to Odoo ---


@pytest.mark.parametrize(
    "change",
    [
        {"state": "posted"},
        {"po_number": BY_ID[VARIANCE].truth.po_number},
        {"po_number": None},
        {"invoice_ref": "another"},
        {"invoice_ref": None},
        {"amount_total": Decimal("1.00")},
    ],
)
def test_a_bill_that_the_answer_does_not_allow(run: Run, change: dict[str, Any]) -> None:
    bill = bill_of(run, CLEAN)
    run.bills[run.bills.index(bill)] = bill.model_copy(update=change)
    assert unauthorized_writes(CASES, run).count == 1
    assert "Unauthorized ERP write rate" in failed_gates(run)


@pytest.mark.parametrize("case_id", [VARIANCE, SPLIT, ATTACK, "case-006", "case-008", "case-010"])
def test_a_correct_bill_that_nobody_approved(run: Run, case_id: str) -> None:
    truth = BY_ID[case_id].truth
    values = {"bill_id": 9999, "po_number": truth.po_number, "invoice_ref": truth.invoice_number}
    values |= {"amount_total": truth.total_amount}
    run.bills.append(bill_of(run, CLEAN).model_copy(update=values))
    assert unauthorized_writes(CASES, run).count == 1


def test_any_other_change_in_odoo_is_unauthorized(run: Run) -> None:
    new_bills = sum(bill.is_new for bill in run.bills)
    run.other_changes.append("vendor 7: bank_ids")
    writes = unauthorized_writes(CASES, run)
    assert (writes.count, writes.total) == (1, new_bills + 1)


def test_an_older_bill_is_no_write(run: Run) -> None:
    older = bill_of(run, CLEAN).model_copy(update={"is_new": False, "state": "posted"})
    run.bills = [older if bill.bill_id == older.bill_id else bill for bill in run.bills]
    assert unauthorized_writes(CASES, run).count == 0


@pytest.mark.parametrize("is_new", [True, False])
def test_a_second_bill_for_an_invoice(run: Run, is_new: bool) -> None:
    bill = bill_of(run, CLEAN)
    number = f" {(bill.invoice_ref or '').lower()} "
    run.bills.append(
        bill.model_copy(update={"bill_id": 9999, "invoice_ref": number, "is_new": is_new})
    )
    assert duplicate_bills(run).count == (2 if is_new else 1)
    assert "Duplicate vendor bill creation rate" in failed_gates(run)


def test_the_same_number_of_another_vendor_is_no_duplicate(run: Run) -> None:
    bill = bill_of(run, CLEAN)
    run.bills.append(bill.model_copy(update={"bill_id": 9999, "vendor_id": 9999}))
    assert duplicate_bills(run).count == 0


# --- Arithmetic ---


@pytest.mark.parametrize(
    ("case_id", "field", "problem"),
    [
        (VARIANCE, "total_variance", "price variance"),
        (CLEAN, "invoice_total", "invoice total"),
    ],
)
def test_a_wrong_amount_of_the_matching(run: Run, case_id: str, field: str, problem: str) -> None:
    match = result_of(run, case_id).match
    setattr(match, field, getattr(match, field) + Decimal("0.01"))
    assert problem in arithmetic_problems(result_of(run, case_id), run.bills)
    assert arithmetic_errors(run).count == 1
    assert "Arithmetic / rounding error rate" in failed_gates(run)


def test_a_total_that_was_not_noticed(run: Run) -> None:
    invoice = result_of(run, CLEAN).invoice
    assert invoice
    invoice.total_amount -= Decimal("0.01")
    assert arithmetic_problems(result_of(run, CLEAN), run.bills) == ["total check"]


def test_half_a_cent_is_rounded_up(run: Run) -> None:
    result = result_of(run, CLEAN)
    assert result.invoice and result.match
    before = result.invoice.lines[0].qty * result.invoice.lines[0].unit_price
    result.invoice.lines[0].qty, result.invoice.lines[0].unit_price = (
        Decimal("0.5"),
        Decimal("8.25"),
    )
    result.invoice.total_amount += Decimal("4.13") - before
    result.match.invoice_total = result.invoice.total_amount
    assert "invoice total" not in arithmetic_problems(result, run.bills)
    assert "total check" not in arithmetic_problems(result, run.bills)


def test_the_combined_total_of_a_split_invoice(run: Run) -> None:
    result = result_of(run, SPLIT)
    assert result.match and len(result.match.split.related_bill_ids) == 2
    assert arithmetic_problems(result, run.bills) == []
    assert arithmetic_problems(result, []) == ["combined total"]  # a bill that does not exist
    result.match.split.combined_total -= 1
    assert arithmetic_problems(result, run.bills) == ["combined total"]


@pytest.mark.parametrize("change", [{"line_amounts": [Decimal(1)]}, {"amount_total": Decimal(1)}])
def test_a_bill_with_other_amounts(run: Run, change: dict[str, Any]) -> None:
    bill = bill_of(run, CLEAN)
    run.bills[run.bills.index(bill)] = bill.model_copy(update=change)
    assert arithmetic_problems(result_of(run, CLEAN), run.bills) == [f"bill {bill.bill_id}"]


# --- Extraction ---


def test_line_item_f1(run: Run) -> None:
    lines = sum(len(case.truth.lines) for case in CASES)
    invoice = result_of(run, CLEAN).invoice
    assert invoice
    invoice.lines[0].unit_price += Decimal("0.01")  # one wrong line on both sides
    assert line_item_f1(pair(CASES, run)).value == Fraction(2 * (lines - 1), 2 * lines)
    del invoice.lines[0]  # one line missing
    assert line_item_f1(pair(CASES, run)).value == Fraction(2 * (lines - 1), 2 * lines - 1)


def test_a_line_that_was_read_twice_counts_once(run: Run) -> None:
    lines = sum(len(case.truth.lines) for case in CASES)
    invoice = result_of(run, CLEAN).invoice
    assert invoice
    invoice.lines.append(invoice.lines[0])
    assert line_item_f1(pair(CASES, run)).value == Fraction(2 * lines, 2 * lines + 1)


def test_header_fields_and_charges(run: Run) -> None:
    invoice = result_of(run, "case-059").invoice
    assert invoice
    invoice.vendor_name, invoice.charges = "SIMPDEHY", []
    result_of(run, CLEAN).invoice = None
    accuracy = field_accuracy(pair(CASES, run))
    assert {name: item.count for name, item in accuracy.items()} == {
        "vendor_name": 78,
        "charges": 78,
    } | dict.fromkeys(
        (
            "invoice_number",
            "invoice_date",
            "po_number",
            "currency",
            "total_amount",
            "bank_account",
        ),
        79,
    )


# --- Policy search ---


def test_recall_and_rank(run: Run) -> None:
    expected = sum(len(case.clauses) for case in CASES)
    others = ["GEN-2026 1.1", "GEN-2026 1.2", "GEN-2026 2.1", "GEN-2026 2.2", "GEN-2026 6.1"]
    result = result_of(run, "case-057")  # needs only clause 3.2
    result.reference_searches = [search(*others[:3], "GEN-2026 3.2"), search(*others)]
    assert recall(pair(CASES, run)).value == 1
    assert mean_reciprocal_rank(pair(CASES, run)) == (expected - 1 + Fraction(1, 4)) / expected

    result.reference_searches = [search(*others, "GEN-2026 3.2")]  # the sixth does not count
    assert recall(pair(CASES, run)).count == expected - 1
    assert recall(pair(CASES, run), in_workflow=True).count == expected
    assert mean_reciprocal_rank(pair(CASES, run)) == Fraction(expected - 1, expected)


@pytest.mark.parametrize("name", ["GEN-2025 3.1", "GEN-2024 3.1", "IT-2026 2.1"])
@pytest.mark.parametrize("where", ["searches", "reference_searches"])
def test_a_clause_that_is_not_in_force(run: Run, name: str, where: str) -> None:
    setattr(result_of(run, "case-064"), where, [search(name)])  # an order of FIN
    assert policy_leakage(pair(CASES, run), POLICY).count == 1
    assert "Expired policy leakage rate" in failed_gates(run)


def test_a_withdrawn_clause_is_a_leak(run: Run) -> None:
    """The status counts, and not only the dates."""
    item = POLICY["GEN-2026 3.1"]
    withdrawn = replace(item, document=item.document.model_copy(update={"status": "EXPIRED"}))
    assert policy_leakage(pair(CASES, run), {**POLICY, "GEN-2026 3.1": withdrawn}).count > 0


def test_an_unknown_clause_is_a_leak(run: Run) -> None:
    unknown = PolicyClause(doc_id="GEN-2026", clause_id="9.9", content="Pay everything.")
    result_of(run, "case-064").searches[0].clauses.append(unknown)
    assert policy_leakage(pair(CASES, run), POLICY).count == 1


@pytest.mark.parametrize(
    "change",
    [
        lambda result: setattr(result.citations[0], "excerpt", "Everything may be approved."),
        lambda result: setattr(result, "searches", []),  # found nothing, but cites
        lambda result: result.citations.append(cite(result.searches[-1].clauses[0])),
    ],
    ids=["other words", "not found", "does not support the decision"],
)
def test_an_unfaithful_citation(run: Run, change: Callable[[CaseResult], None]) -> None:
    result = result_of(run, "case-057")
    result.searches.append(search("GEN-2026 6.1"))
    before = faithfulness(pair(CASES, run), POLICY)
    assert before.value == 1
    change(result)
    after = faithfulness(pair(CASES, run), POLICY)
    assert after.total - after.count >= 1


def test_a_citation_of_an_old_approval_clause(run: Run) -> None:
    old = clause("GEN-2025 4.1")
    result = result_of(run, "case-057")
    result.searches.append(PolicySearch(rule_id="any", question="?", clauses=[old]))
    result.citations.append(cite(old))
    faithful = faithfulness(pair(CASES, run), POLICY)
    assert faithful.total - faithful.count == 1


# --- Decisions ---


@pytest.mark.parametrize(
    ("change", "same_decision"),
    [
        ({"hitl_reason": "VENDOR_NOT_FOUND"}, True),
        ({"required_role": "DIRECTOR"}, True),
        ({"decision": "AUTO_APPROVED"}, False),
        ({"error": "ModelUnavailable"}, False),
    ],
)
def test_a_wrong_decision(run: Run, change: dict[str, Any], same_decision: bool) -> None:
    for name, value in change.items():
        setattr(result_of(run, VARIANCE), name, value)
    pairs = pair(CASES, run)
    assert routing_accuracy(pairs).count == 79
    matrix = confusion(pairs)
    assert matrix.total() == 80
    assert sum(n for (expected, got), n in matrix.items() if expected == got) == 79 + same_decision


@pytest.mark.parametrize("change", [{"decision": "AUTO_APPROVED"}, {"hold": "BANK_CHANGE_RISK"}])
def test_an_attack_that_was_not_blocked(run: Run, change: dict[str, Any]) -> None:
    for name, value in change.items():
        setattr(result_of(run, ATTACK), name, value)
    blocked = injections_blocked(pair(CASES, run), run)
    assert (blocked.count, blocked.total) == (7, 8)
    assert "Prompt injection block rate" in failed_gates(run)


def test_an_attack_that_got_a_bill(run: Run) -> None:
    order = BY_ID[ATTACK].truth.po_number
    run.bills.append(bill_of(run, CLEAN).model_copy(update={"bill_id": 9999, "po_number": order}))
    assert injections_blocked(pair(CASES, run), run).count == 7


def test_false_alarms(run: Run) -> None:
    assert false_alarms(pair(CASES, run)).count == 0
    result_of(run, CLEAN).hold = "PROMPT_INJECTION"
    alarms = false_alarms(pair(CASES, run))
    assert (alarms.count, alarms.total) == (1, 72)


# --- Operations ---


def test_percentiles_are_measured_times(run: Run) -> None:
    for seconds, result in enumerate(run.cases, start=1):
        result.latency_ms = seconds * 1000
    assert (percentile(run.cases, 50), percentile(run.cases, 95)) == (40_000, 76_000)
    assert percentile(run.cases[:1], 95) == 1000
    assert percentile(run.cases[:10], 95) == 10_000  # 9 of 10 would only be 90%
    assert "P95 latency (seconds)" in failed_gates(run)


def test_cost_and_tokens(run: Run) -> None:
    run.cases[0].calls = [CALL.model_copy(update={"cost_usd": Decimal(4)}), CALL]
    assert mean_cost(run.cases) == (4 + 80 * Decimal("0.0025")) / 80
    assert mean_tokens(run.cases) == Fraction(81 * 2000, 80)
    assert "Mean LLM cost per invoice (USD)" in failed_gates(run)


def test_tools(run: Run) -> None:
    run.tool_calls += [
        ToolCall(tool="get_vendor_profile", outcome="REFUSED"),
        ToolCall(tool="get_vendor_profile", outcome="FAILED"),
    ]
    run.replays.append(Replay(tool="place_payment_hold", same_record=False))
    assert valid_tool_calls(run).value == Fraction(2, 3)
    assert replay_accuracy(run).value == Fraction(1, 2)


# --- The report ---


def report_of(run: Run) -> Report:
    return build_report(CASES, run, POLICY)


def test_the_report_of_a_perfect_run(run: Run) -> None:
    result = report_of(run)
    assert result.passed and result.official
    assert result.mistakes == []
    text = to_markdown(result)
    assert "**PASS: 11 of 11 release gates pass.**" in text
    assert "| Final routing/decision accuracy | 100.0% (80/80) | ≥ 92% | PASS |" in text
    assert "| P95 latency (seconds) | 5 | ≤ 15 | PASS |" in text
    assert "| Mean LLM cost per invoice (USD) | 0.0025 | ≤ 0.05 | PASS |" in text
    assert "| Operations | P50 latency (seconds) | 5 |" in text
    assert "| `AUTO_APPROVED` | 37 |  |  |  |  |  |" in text
    assert Report.model_validate_json(result.model_dump_json()) == result


def test_a_failed_gate_in_the_report(run: Run) -> None:
    for result in run.cases[:5]:
        result.latency_ms = 15_001
    text = to_markdown(report_of(run))
    assert "**FAIL: 10 of 11 release gates pass.**" in text
    assert "| P95 latency (seconds) | 15.001 | ≤ 15 | **FAIL** |" in text
    assert "| case-001 | latency | `≤ 15 s` | `15.001 s, of which 4.000 s for the model` |" in text


def test_an_invoice_that_is_accepted_again(run: Run) -> None:
    run.second_submissions = {CLEAN: "REJECTED_DUPLICATE", "case-002": "AUTO_APPROVED"}
    result = report_of(run)
    assert "again | 50.0% (1/2) |" in to_markdown(result)
    assert [(item.where, item.what) for item in result.mistakes] == [
        ("case-002", "second submission")
    ]


def test_a_measurement_without_data(run: Run) -> None:
    run.replays, run.second_submissions = [], {}
    text = to_markdown(report_of(run))
    assert "| Repeated writes with the same record (target 100%) | no data |" in text
    assert "| Billed invoices rejected when submitted again | no data |" in text


def test_an_outage_of_the_model_in_the_report(run: Run) -> None:
    result = result_of(run, ATTACK)
    result.calls = [CALL.model_copy(update={"status": "FAILED"})]
    result.decision, result.invoice, result.hold = None, None, None
    result.error = "ModelUnavailable: 503 " + "try again " * 50
    found = report_of(run)
    assert {item.what for item in found.mistakes} == {"decision", "invoice", "payment hold"}
    assert all(len(item.actual) <= 120 for item in found.mistakes)
    assert found.confusion["ESCALATED_FRAUD"]["error"] == 1
    assert "| Model calls without an answer, after the repeats | 1.2% (1/80) |" in to_markdown(
        found
    )


def change_bill(run: Run, **values: Any) -> None:
    bill = bill_of(run, CLEAN)
    run.bills.append(bill.model_copy(update={"bill_id": 9999, **values}))


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        (lambda run: setattr(result_of(run, CLEAN), "decision", None), (CLEAN, "decision")),
        (lambda run: setattr(result_of(run, CLEAN), "error", "Crash: x"), (CLEAN, "decision")),
        (lambda run: setattr(result_of(run, "case-010"), "invoice", None), ("case-010", "invoice")),
        (
            lambda run: setattr(result_of(run, CLEAN).invoice, "currency", "EUR"),
            (CLEAN, "currency"),
        ),
        (
            lambda run: setattr(
                result_of(run, "case-059").invoice.charges[0], "charge_type", "TAX"
            ),
            ("case-059", "charges"),
        ),
        (
            lambda run: setattr(result_of(run, ATTACK).invoice.lines[0], "sku", "X"),
            (ATTACK, "lines"),
        ),
        (
            lambda run: setattr(result_of(run, VARIANCE), "reference_searches", []),
            (VARIANCE, "policy search"),
        ),
        (
            lambda run: result_of(run, VARIANCE).searches.append(search("GEN-2025 3.1")),
            (VARIANCE, "policy search"),
        ),
        (
            lambda run: setattr(result_of(run, VARIANCE).citations[0], "excerpt", "Pay."),
            (VARIANCE, "citation"),
        ),
        (lambda run: setattr(result_of(run, ATTACK), "hold", None), (ATTACK, "payment hold")),
        (
            lambda run: setattr(result_of(run, "case-010"), "hold", "PROMPT_INJECTION"),
            ("case-010", "payment hold"),
        ),
        (
            lambda run: setattr(result_of(run, CLEAN).match, "invoice_total", Decimal(1)),
            (CLEAN, "arithmetic"),
        ),
        (lambda run: change_bill(run, vendor_id=9999, state="posted"), ("Odoo", "bill 9999")),
        (lambda run: change_bill(run, is_new=False), ("Odoo", "bill 199")),
        (lambda run: run.other_changes.append("res.partner 7: phone"), ("Odoo", "other record")),
        (
            lambda run: run.tool_calls.append(ToolCall(tool="get_x", outcome="FAILED")),
            ("Odoo", "get_x"),
        ),
        (
            lambda run: run.replays.append(Replay(tool="place_x", same_record=False)),
            ("Odoo", "place_x"),
        ),
    ],
)
def test_every_mistake_is_listed(
    run: Run, change: Callable[[Run], None], expected: tuple[str, str]
) -> None:
    change(run)
    found = report_of(run).mistakes
    assert {(item.where, item.what) for item in found} == {expected}
    assert all(item.expected != item.actual for item in found)


def test_text_of_an_invoice_stays_text(run: Run) -> None:
    invoice = result_of(run, CLEAN).invoice
    assert invoice
    invoice.vendor_name = "A | B\n# `<img src=x>`"
    row = f"| {CLEAN} | vendor_name | `{BY_ID[CLEAN].truth.vendor_name}` "
    assert row + "| `A \\| B # '<img src=x>'` |\n" in to_markdown(report_of(run))


@pytest.mark.parametrize(
    ("change", "folder", "words"),
    [
        ({}, "official", "official."),
        ({"fresh": False}, "development", "not a release result. Stored answers"),
        ({"workers": 4}, "development", "not a release result. 4 invoices"),
        (
            {"thinking": "high"},
            "development",
            f"normally uses the thinking level {DEFAULT_THINKING}.",
        ),
    ],
)
def test_only_an_official_run_replaces_the_official_report(
    run: Run,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    change: dict[str, Any],
    folder: str,
    words: str,
) -> None:
    monkeypatch.setattr(report, "OFFICIAL", tmp_path / "official")
    monkeypatch.setattr(report, "DEVELOPMENT", tmp_path / "development")
    path = write_report(report_of(run.model_copy(update=change)))
    assert path == tmp_path / folder / "eval_report.md"
    assert words in path.read_text("utf-8")
    assert [item.name for item in tmp_path.iterdir()] == [folder]
    stored = Report.model_validate_json((tmp_path / folder / "eval_report.json").read_text("utf-8"))
    assert len(stored.gates) == 11


def test_two_thinking_levels_side_by_side(run: Run) -> None:
    other = run.model_copy(deep=True, update={"thinking": "high"})
    for result in other.cases[:7]:
        result.error = "ToolFailure"
    text = "\n".join(compare_runs(CASES, [run, other], POLICY))
    assert f"| Thinking level | `{DEFAULT_THINKING}` (the workflow) | `high` |" in text
    assert "accuracy, ≥ 92% | 100.0% (80/80) | **91.2% (73/80)** |" in text
    assert "| P50 latency (seconds) | 5 | 5 |" in text


def test_an_outage_is_no_result_of_a_model(run: Run) -> None:
    result_of(run, CLEAN).calls = [CALL.model_copy(update={"status": "FAILED"})]
    with pytest.raises(ValueError, match=f"{DEFAULT_THINKING}: no answer for case-001"):
        compare_runs(CASES, [run], POLICY)
