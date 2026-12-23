"""Needs the running Docker stack: uv run --env-file .env pytest tests/integration"""

import pytest
from seed_fatura_to_odoo import MANIFEST, delete_draft_bills, seed_case, verify_case

from golden.models import Case, Manifest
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
    seed_case(odoo, case)
    assert delete_draft_bills(odoo, [case]) == 1
    assert [problem.partition(":")[0] for problem in verify_case(odoo, case)] == ["bills"]
    assert seed_case(odoo, case) == 1
    assert verify_case(odoo, case) == []


def test_verify_reports_differences(odoo: OdooClient) -> None:
    case = CASES[0]
    seed_case(odoo, case)
    changed = case.model_copy(deep=True)
    changed.odoo.vendor_bank_accounts = ["999"]
    changed.odoo.department = "IT"
    problems = verify_case(odoo, changed)
    assert [problem.partition(":")[0] for problem in problems] == ["order tag", "bank accounts"]
