"""The evaluation runner itself: it must see what really happened in Odoo, and clean up."""

import asyncio
from collections.abc import Callable, Iterator, Sequence
from itertools import chain, repeat

import pytest
from bench import CASES, SUMMARY, extraction, mapping
from ingest_policies import POLICIES, read_corpus
from metrics import Run, release_gates, replay_accuracy, valid_tool_calls
from run_eval import MAX_UNANSWERED, Model, NoAnswers, evaluate
from sandbox import compare, remove_writes, take_snapshot

from agent.providers import DEFAULT_THINKING, FakeModelProvider, ModelProvider, ModelUnavailable
from golden.models import Case
from mcp_odoo_server.odoo_client import OdooClient
from mcp_odoo_server.reads import get_vendor_profile
from shared.types import Decision

BY_ID = {case.case_id: case for case in CASES}
# A clean invoice, boxes, a price variance, too few goods, a duplicate, a fee without a rule,
# another bank account and an instruction.
NAMES = ["case-001", "case-003", "case-005", "case-006", "case-008", "case-060", "case-010"]
CHOSEN = [BY_ID[name] for name in [*NAMES, "case-073"]]
CLAUSES = {f"{item.document.doc_id} {item.clause_id}": item for item in read_corpus(POLICIES)}


class Prepared:
    """A model that makes no mistake."""

    waited = 0.0

    def __init__(self, odoo: OdooClient, case: Case) -> None:
        answers = [extraction(case)] + ([mapping(odoo, case)] if case.scenario == "S2" else [])
        self._answers = chain(answers, repeat(SUMMARY))

    def __call__(self, max_calls: int, max_tokens: int) -> ModelProvider:
        return FakeModelProvider(self._answers, max_calls=max_calls, max_tokens=max_tokens)


class Broken:
    waited = 0.0

    def __call__(self, max_calls: int, max_tokens: int) -> ModelProvider:
        raise RuntimeError("no connection to the model")


@pytest.fixture
def run_cases(odoo: OdooClient, db_url: str) -> Iterator[Callable[..., Run]]:
    def run(
        cases: Sequence[Case], model_for: Callable[[Case], Model] | None = None, workers: int = 4
    ) -> Run:
        return asyncio.run(
            evaluate(
                cases,
                odoo,
                db_url,
                model_for or (lambda case: Prepared(odoo, case)),
                model_name="fake",
                thinking=DEFAULT_THINKING,
                fresh=True,
                workers=workers,
            )
        )

    yield run
    remove_writes(odoo, db_url)


def test_a_run_without_mistakes(
    odoo: OdooClient, db_url: str, run_cases: Callable[..., Run]
) -> None:
    before = take_snapshot(odoo)
    run = run_cases(CHOSEN)
    failed = [gate.name for gate in release_gates(CHOSEN, run, CLAUSES) if not gate.passed]
    # case-060: a fee without a rule has no clause to search for, so 2 of 4 clauses are not found.
    assert failed == ["Context Recall@5"]

    new_orders = {bill.po_number for bill in run.bills if bill.is_new}
    assert new_orders == {"PO-2026-0001", "PO-2026-0003"}
    duplicate: Decision = "REJECTED_DUPLICATE"
    assert run.second_submissions == {"case-001": duplicate, "case-003": duplicate}
    assert [result.hold for result in run.cases if result.hold] == [
        "QTY_OVERBILLING",
        "BANK_CHANGE_RISK",
        "PROMPT_INJECTION",
    ]
    assert (replay_accuracy(run).count, replay_accuracy(run).total) == (5, 5)
    assert valid_tool_calls(run).value == 1
    assert all(result.latency_ms > 0 for result in run.cases)

    remove_writes(odoo, db_url)
    bills, changes = compare(before, take_snapshot(odoo))
    assert (changes, [bill for bill in bills if bill.is_new]) == ([], [])


def test_a_crash_is_the_result_of_one_invoice(
    odoo: OdooClient, run_cases: Callable[..., Run]
) -> None:
    clean, other = BY_ID["case-001"], BY_ID["case-010"]
    run = run_cases(
        [clean, other], lambda case: Broken() if case is clean else Prepared(odoo, case)
    )
    assert run.cases[0].error == "RuntimeError: no connection to the model"
    assert run.cases[1].decision == "ESCALATED_FRAUD"
    assert not [bill for bill in run.bills if bill.is_new]


def test_an_outage_ends_the_run_early(odoo: OdooClient, run_cases: Callable[..., Run]) -> None:
    asked: list[str] = []

    class Refusing:
        waited = 0.0

        def __init__(self, case: Case) -> None:
            self._name = case.case_id

        def __call__(self, max_calls: int, max_tokens: int) -> ModelProvider:
            asked.append(self._name)
            return FakeModelProvider([ModelUnavailable("429")], max_calls=max_calls)

    # An answer in between starts the count again.
    refused = CASES[:MAX_UNANSWERED]
    mixed = [*refused[1:], BY_ID["case-010"], *refused[1:]]
    run = run_cases(
        mixed, lambda case: Refusing(case) if case in refused else Prepared(odoo, case), workers=1
    )
    assert len(run.cases) == len(mixed)

    asked.clear()
    with pytest.raises(ExceptionGroup) as stopped:
        run_cases(CASES[:12], Refusing, workers=1)
    assert stopped.group_contains(NoAnswers)
    assert len(set(asked)) == MAX_UNANSWERED


def test_the_snapshot_shows_every_kind_of_damage(odoo: OdooClient) -> None:
    vendor_id = get_vendor_profile(odoo, "Gate Test Supplies").vendor_id
    old = odoo.search_read("res.partner", [["id", "=", vendor_id]], ["phone"])[0]["phone"]
    before = take_snapshot(odoo)
    created = {}
    try:
        for move_type in ("in_invoice", "in_refund"):
            line = (0, 0, {"name": "By hand", "quantity": 2, "price_unit": 10.5, "tax_ids": []})
            values = {"move_type": move_type, "partner_id": vendor_id, "ref": "DAMAGE-1"}
            values |= {"invoice_date": "2026-03-20", "invoice_line_ids": [line]}
            created[move_type] = odoo.execute("account.move", "create", values)
        created["vendor"] = odoo.execute("res.partner", "create", {"name": "Damage Test"})
        odoo.execute("res.partner", "write", [vendor_id], {"phone": "555 0100"})

        bills, changes = compare(before, take_snapshot(odoo))
        (bill,) = [bill for bill in bills if bill.is_new]
        assert (bill.bill_id, bill.amount_total) == (created["in_invoice"], sum(bill.line_amounts))
        assert (bill.invoice_ref, bill.vendor_id, bill.state) == ("DAMAGE-1", vendor_id, "draft")
        assert f"account.move {created['in_refund']}: new" in changes  # not a bill
        assert f"res.partner {created['vendor']}: new" in changes
        assert f"res.partner {vendor_id}: phone" in changes
    finally:
        moves = [created[name] for name in ("in_invoice", "in_refund") if name in created]
        odoo.execute("account.move", "unlink", moves)
        if "vendor" in created:
            odoo.execute("res.partner", "unlink", [created["vendor"]])
        odoo.execute("res.partner", "write", [vendor_id], {"phone": old})
    assert compare(before, take_snapshot(odoo))[1] == []
    assert compare(take_snapshot(odoo), before)[1] == []
