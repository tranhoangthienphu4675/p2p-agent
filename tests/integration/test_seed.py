"""Needs the running Docker stack: uv run --env-file .env pytest tests/integration"""

from collections.abc import Iterator
from datetime import timedelta
from decimal import Decimal

import pytest
from bench import order_case
from seed_fatura_to_odoo import MANIFEST, delete_draft_bills, seed_case, verify_case

from golden.models import Case, EarlierBill, Manifest
from mcp_odoo_server.odoo_client import OdooClient

CASES = Manifest.model_validate_json(MANIFEST.read_text(encoding="utf-8")).cases


@pytest.fixture(scope="module")
def odoo() -> OdooClient:
    return OdooClient.from_env()


@pytest.mark.parametrize("case", CASES, ids=lambda case: case.case_id)
def test_seeding_again_changes_nothing(odoo: OdooClient, case: Case) -> None:
    seed_case(odoo, case)
    assert seed_case(odoo, case) == 0
    assert verify_case(odoo, case) == []


def test_reset_deletes_draft_bills_and_seeding_restores_them(odoo: OdooClient) -> None:
    case = next(case for case in CASES if case.odoo.already_billed)
    of_vendor = [other for other in CASES if other.truth.vendor_name == case.truth.vendor_name]
    for other in of_vendor:
        seed_case(odoo, other)
    bills = sum(other.odoo.already_billed + len(other.odoo.earlier_bills) for other in of_vendor)
    assert delete_draft_bills(odoo, [case]) == bills
    assert [problem.partition(":")[0] for problem in verify_case(odoo, case)] == ["bills"]
    assert sum(seed_case(odoo, other) for other in of_vendor) == bills
    assert verify_case(odoo, case) == []


@pytest.fixture
def split(odoo: OdooClient) -> Iterator[Case]:
    """An order of the test vendor, whose bills may be deleted."""
    case = order_case(905, ("3000.00", "3000.00"))
    seed_case(odoo, case)
    yield case
    delete_draft_bills(odoo, [case])


def test_earlier_bills(odoo: OdooClient, split: Case) -> None:
    case = split.model_copy(deep=True)
    case.odoo.earlier_bills = [
        EarlierBill(invoice_number=f"GATE-905-{days}", days_before=days, amount=Decimal(500))
        for days in (3, 8)
    ]
    assert [problem.partition(":")[0] for problem in verify_case(odoo, case)] == ["bills"]
    assert seed_case(odoo, case) == 2
    assert seed_case(odoo, case) == 0
    assert verify_case(odoo, case) == []


@pytest.mark.parametrize(("days", "matters"), [(7, True), (8, False), (-7, True), (-8, False)])
def test_only_close_bills_of_the_vendor_matter(
    odoo: OdooClient, split: Case, days: int, matters: bool
) -> None:
    """The same vendor may have other cases."""
    other = split.model_copy(deep=True)
    other.truth.invoice_date -= timedelta(days=days)
    other.odoo.earlier_bills = [
        EarlierBill(invoice_number="GATE-905-X", days_before=0, amount=Decimal(500))
    ]
    seed_case(odoo, other)
    assert [problem.partition(":")[0] for problem in verify_case(odoo, split)] == (
        ["bills"] if matters else []
    )


def test_verify_reports_differences(odoo: OdooClient) -> None:
    case = CASES[0]
    seed_case(odoo, case)
    changed = case.model_copy(deep=True)
    changed.odoo.vendor_bank_accounts = ["999"]
    changed.odoo.department = "IT"
    problems = verify_case(odoo, changed)
    assert [problem.partition(":")[0] for problem in problems] == ["order tag", "bank accounts"]
