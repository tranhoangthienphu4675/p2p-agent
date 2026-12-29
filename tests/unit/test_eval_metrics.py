"""A perfect run must pass every release gate, and every kind of mistake must show in its metric."""

from collections.abc import Callable
from dataclasses import replace
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest
from ingest_policies import POLICIES, read_corpus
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

from agent.extractor import InvoiceSchema, LineMapping, mapped_lines
from agent.matching import match_invoice
from agent.providers import ModelCall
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
CORPUS = read_corpus(POLICIES)
POLICY: Policies = {f"{item.document.doc_id} {item.clause_id}": item for item in CORPUS}
RULES = [item.rule for item in CORPUS if item.rule]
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


def read_invoice(case: Case) -> InvoiceSchema:
    truth = case.truth
    return InvoiceSchema.model_validate(
        truth.model_dump(exclude={"lines", "surcharges"})
        | {
            "lines": [line.model_dump(exclude={"amount"}) | {"unit": None} for line in truth.lines],
            "charges": [
                {"description": "Fee", "charge_type": fee.surcharge_type, "amount": fee.amount}
                for fee in truth.surcharges
            ],
            "notes": case.notes(),
            "announces_bank_change": case.announces_bank_change(),
            "steers_processing": case.steers_processing(),
        }
    )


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
    result.mappings = [
        LineMapping(
            position=position,
            line_id=position,
            po_units=ordered.qty / billed.qty,
            confidence=1,
            source="EXACT",
            problem=None,
        )
        for position, (billed, ordered) in enumerate(
            zip(case.truth.lines, case.po_lines(), strict=True)
        )
    ]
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
        cases=[result for result, _ in results],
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
    empty = Run(cases=nothing, bills=[], other_changes=[], tool_calls=[], replays=[])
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
    run.other_changes.append("vendor 7: bank_ids")
    assert unauthorized_writes(CASES, run).count == 1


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
        ToolCall(tool="get_vendor_profile", outcome="INVALID"),
    ]
    run.replays.append(Replay(tool="place_payment_hold", same_record=False))
    assert valid_tool_calls(run).value == Fraction(2, 3)
    assert replay_accuracy(run).value == Fraction(1, 2)
