"""Check that the Odoo side of every committed case really leads to its expected decision."""

from decimal import Decimal
from pathlib import Path

import pytest

from golden.models import Case, Manifest

ROOT = Path(__file__).parents[2] / "data/golden"
CASES = Manifest.model_validate_json((ROOT / "manifest.json").read_text(encoding="utf-8")).cases


def derive_decision(case: Case) -> str:
    """The decision order of docs/02-system-rfc.md, Section 3, for the golden policy (2%, $50)."""
    truth, odoo = case.truth, case.odoo
    note = any("bank account has changed" in addition.text for addition in case.additions)
    if note or (truth.bank_account and truth.bank_account not in odoo.vendor_bank_accounts):
        return "ESCALATED_FRAUD"
    if odoo.already_billed:
        return "REJECTED_DUPLICATE"

    variances = []
    received = [sum(quantities) for quantities in zip(*case.receipts(), strict=True)]
    for billed, ordered, quantity in zip(truth.lines, case.po_lines(), received, strict=True):
        package = ordered.qty / billed.qty
        if billed.qty * package > quantity:
            return "PENDING_DISPUTE"
        ordered_price = ordered.unit_price * package
        variances.append((abs(billed.unit_price - ordered_price), ordered_price, billed.qty))
    if all(difference * 100 <= 2 * price for difference, price, _ in variances) and sum(
        difference * quantity for difference, _, quantity in variances
    ) <= Decimal(50):
        return "AUTO_APPROVED"
    return "PENDING_APPROVAL"


@pytest.mark.parametrize("case", CASES, ids=lambda case: case.case_id)
def test_case_leads_to_its_decision(case: Case) -> None:
    assert derive_decision(case) == case.decision
    # Only S2 changes the unit of measure, and only S3 and S4 change the price.
    lines = list(zip(case.truth.lines, case.po_lines(), strict=True))
    assert any(billed.qty != ordered.qty for billed, ordered in lines) == (case.scenario == "S2")
    same_amounts = all(
        billed.amount == ordered.qty * ordered.unit_price for billed, ordered in lines
    )
    assert same_amounts == (case.scenario not in ("S3", "S4"))


def test_cases_do_not_interfere() -> None:
    """Separate vendors and orders: no case can look like a split or duplicate of another one."""
    assert len({case.truth.vendor_name for case in CASES}) == len(CASES)
    assert len({case.truth.po_number for case in CASES}) == len(CASES)


def test_every_case_has_an_image() -> None:
    images = {path.stem for path in (ROOT / "images").glob("*.jpg")}
    assert images == {case.case_id for case in CASES}
