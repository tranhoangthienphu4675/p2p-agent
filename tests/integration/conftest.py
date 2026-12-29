"""Shared by the tests of the workflow and of the API.

The rows for agent_db go to a temporary schema, because the audit log refuses deletions. What a
test writes to Odoo is removed after it.
"""

import os
import uuid
from collections.abc import Iterator

import psycopg
import pytest
from bench import CASES, Bench
from ingest_policies import POLICIES, read_corpus, store
from seed_fatura_to_odoo import seed_case

from agent.rag import embed_clauses
from mcp_odoo_server.odoo_client import OdooClient


@pytest.fixture(scope="session")
def odoo() -> OdooClient:
    client = OdooClient.from_env()
    for case in CASES:
        seed_case(client, case)
    return client


@pytest.fixture(scope="module")
def db_url() -> Iterator[str]:
    """agent_db with an empty copy of every table in front of the real ones."""
    schema, url = f"test_{uuid.uuid4().hex}", os.environ["AGENT_DB_URL"]
    tables = ["policy_chunks", "policy_rules", "idempotency_records", "approval_requests"]
    tables += ["decision_records", "payment_holds", "audit_logs"]
    test_url = f"{url}?options=-csearch_path%3D{schema}%2Cpublic"
    with psycopg.connect(url) as conn:
        conn.execute(f"CREATE SCHEMA {schema}")
        for table in tables:
            conn.execute(f"CREATE TABLE {schema}.{table} (LIKE public.{table} INCLUDING ALL)")
    try:
        with psycopg.connect(test_url) as conn:
            corpus = read_corpus(POLICIES)
            store(conn, corpus, embed_clauses([clause.content for clause in corpus]))
        yield test_url
    finally:
        with psycopg.connect(url) as conn:
            conn.execute(f"DROP SCHEMA {schema} CASCADE")


@pytest.fixture
def bench(odoo: OdooClient, db_url: str) -> Iterator[Bench]:
    created = Bench(odoo, db_url)
    yield created
    created.clean()
