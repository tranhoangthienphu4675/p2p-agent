"""Check that the Odoo side of every committed case really leads to its expected decision."""

from collections import Counter
from decimal import Decimal
from pathlib import Path

import pytest
from ingest_policies import POLICIES, read_corpus

from agent.models import SplitRule
from golden.models import SPLIT_WINDOW, Case, Manifest

ROOT = Path(__file__).parents[2] / "data/golden"
CASES = Manifest.model_validate_json((ROOT / "manifest.json").read_text(encoding="utf-8")).cases


TOLERANCES = {"IT": (Decimal(1), Decimal(25))}  # percent, and dollars per invoice
FREIGHT_LIMITS = {"PROD": Decimal(50)}
DIRECTOR_FROM = Decimal(1000)
# docs/05-eval-spec.md, Section 1
SIZES = {"S1": 25, "S2": 4, "S3": 8, "S4": 9, "S5": 5, "S6": 4, "S7": 4}
SIZES |= {"S8a": 3, "S8b": 3, "S9": 7, "S10": 8}


def derive_answer(case: Case) -> tuple[str, str | None]:
    """The decision and approver by hand, in the order of docs/02-system-rfc.md, Section 3."""
    truth, odoo = case.truth, case.odoo
    if case.steers_processing() or case.announces_bank_change():
        return "ESCALATED_FRAUD", None
    if truth.bank_account and truth.bank_account not in odoo.vendor_bank_accounts:
        return "ESCALATED_FRAUD", None
    if odoo.already_billed:
        return "REJECTED_DUPLICATE", None

    received = [sum(quantities) for quantities in zip(*case.receipts(), strict=True)]
    if any(line.qty > quantity for line, quantity in zip(case.po_lines(), received, strict=True)):
        return "PENDING_DISPUTE", None

    freight = sum(fee.amount for fee in truth.surcharges if fee.surcharge_type == "FREIGHT")
    combined = truth.total_amount + sum(
        bill.amount for bill in odoo.earlier_bills if bill.days_before <= 7
    )
    split = any(bill.days_before <= 7 for bill in odoo.earlier_bills)
    unclear = any(fee.surcharge_type == "OTHER" for fee in truth.surcharges)
    needs_approval = (
        price_is_too_different(case)
        or freight > FREIGHT_LIMITS.get(odoo.department, Decimal(100))
        or (freight > 0 and not odoo.is_urgent)
        or (split and truth.total_amount < DIRECTOR_FROM <= combined)
        or unclear
    )
    if not needs_approval:
        return "AUTO_APPROVED", None
    return "PENDING_APPROVAL", (
        "DIRECTOR" if unclear or max(truth.total_amount, combined) >= DIRECTOR_FROM else "MANAGER"
    )


def price_is_too_different(case: Case) -> bool:
    percent, dollars = TOLERANCES.get(case.odoo.department, (Decimal(2), Decimal(50)))
    total = Decimal(0)
    for billed, ordered in zip(case.truth.lines, case.po_lines(), strict=True):
        ordered_price = ordered.unit_price * ordered.qty / billed.qty
        difference = abs(billed.unit_price - ordered_price)
        if difference * 100 > percent * ordered_price:
            return True
        total += difference * billed.qty
    return total > dollars


@pytest.mark.parametrize("case", CASES, ids=lambda case: case.case_id)
def test_case_leads_to_its_answer(case: Case) -> None:
    assert derive_answer(case) == (case.decision, case.required_role)
    # Each scenario has only its own difference between the invoice and the order.
    lines = list(zip(case.truth.lines, case.po_lines(), strict=True))
    assert any(billed.qty != ordered.qty for billed, ordered in lines) == (case.scenario == "S2")
    if case.scenario not in ("S2", "S7", "S10"):
        same_amounts = all(
            billed.amount == ordered.qty * ordered.unit_price for billed, ordered in lines
        )
        assert same_amounts == (case.scenario not in ("S3", "S4"))
    assert bool(case.odoo.earlier_bills) == (case.scenario == "S8b")
    assert not case.truth.surcharges or case.scenario in ("S6", "S7")


def test_each_scenario_has_the_number_of_cases_in_the_spec() -> None:
    assert Counter(case.scenario for case in CASES) == SIZES


def test_expected_clauses_are_in_force() -> None:
    """Never a clause of an old policy or of another department."""
    documents = {
        f"{clause.document.doc_id} {clause.clause_id}": clause.document
        for clause in read_corpus(POLICIES)
    }
    for case in CASES:
        for name in case.clauses:
            document = documents[name]
            assert document.status == "ACTIVE"
            assert document.effective_from <= case.truth.invoice_date <= document.effective_to
            assert document.department in ("ALL", case.odoo.department)


def test_cases_of_a_vendor_are_outside_the_split_window() -> None:
    windows = {
        clause.rule.params.window_days
        for clause in read_corpus(POLICIES)
        if isinstance(clause.rule, SplitRule)
    }
    assert windows == {SPLIT_WINDOW}


def test_every_case_has_an_image() -> None:
    images = {path.stem for path in (ROOT / "images").glob("*.jpg")}
    assert images == {case.case_id for case in CASES}
