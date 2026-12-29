"""Shared by the tests of the workflow and of the API.

The rows for agent_db go to a temporary schema, because the audit log refuses deletions. What a
test writes to Odoo is removed after it.
"""

import os
from collections.abc import Iterator

import pytest
from bench import CASES, Bench
from sandbox import temporary_agent_db
from seed_fatura_to_odoo import seed_case

from mcp_odoo_server.odoo_client import OdooClient


@pytest.fixture(scope="session")
def odoo() -> OdooClient:
    client = OdooClient.from_env()
    for case in CASES:
        seed_case(client, case)
    return client


@pytest.fixture(scope="module")
def db_url() -> Iterator[str]:
    with temporary_agent_db(os.environ["AGENT_DB_URL"]) as url:
        yield url


@pytest.fixture
def bench(odoo: OdooClient, db_url: str) -> Iterator[Bench]:
    created = Bench(odoo, db_url)
    yield created
    created.clean()
