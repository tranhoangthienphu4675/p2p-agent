"""Needs the running Docker stack and scripts/init_agent_db.sql. Every test cleans up."""

import asyncio
import os
import uuid
from collections.abc import Iterator

import psycopg
import pytest

from agent.graph import open_checkpointer

TABLES = {
    "policy_chunks",
    "policy_rules",
    "idempotency_records",
    "approval_requests",
    "decision_records",
    "payment_holds",
    "audit_logs",
}


@pytest.fixture
def conn() -> Iterator[psycopg.Connection]:
    with psycopg.connect(os.environ["AGENT_DB_URL"]) as connection:
        yield connection
        connection.rollback()


def add_request(
    conn: psycopg.Connection, approval_id: str, reason: str, payload_hash: str | None
) -> None:
    conn.execute(
        """
        INSERT INTO approval_requests
            (approval_id, thread_id, hitl_reason, payload_hash, invoice_ref,
             required_role, brief_json)
        VALUES (%s, 'test-thread', %s, %s, 'INV-1', 'MANAGER', '{}')
        """,
        (approval_id, reason, payload_hash),
    )


def test_all_core_tables_exist(conn: psycopg.Connection) -> None:
    rows = conn.execute("SELECT tablename FROM pg_tables WHERE schemaname = 'public'").fetchall()
    assert {row[0] for row in rows} >= TABLES


def test_thread_has_at_most_one_open_request(conn: psycopg.Connection) -> None:
    add_request(conn, "a1", "MISSING_PO", None)
    with pytest.raises(psycopg.errors.UniqueViolation), conn.transaction():
        add_request(conn, "a2", "VARIANCE_APPROVAL", "hash")

    conn.execute(
        """
        UPDATE approval_requests
        SET status = 'DECIDED', decision = 'APPROVE', decided_by = 'u1', decided_at = now()
        WHERE approval_id = 'a1'
        """
    )
    add_request(conn, "a2", "VARIANCE_APPROVAL", "hash")


@pytest.mark.parametrize(
    ("reason", "payload_hash"), [("LINE_MAPPING_CONFIRM", "hash"), ("VARIANCE_APPROVAL", None)]
)
def test_only_write_reasons_carry_a_payload_hash(
    conn: psycopg.Connection, reason: str, payload_hash: str | None
) -> None:
    with pytest.raises(psycopg.errors.CheckViolation):
        add_request(conn, "a1", reason, payload_hash)


def test_hold_without_po_needs_an_idempotency_record(conn: psycopg.Connection) -> None:
    insert_hold = """
        INSERT INTO payment_holds
            (idempotency_key, invoice_ref, risk_code, reason, evidence_summary)
        VALUES ('test-key', 'INV-1', 'PROMPT_INJECTION', 'r', 'e')
    """
    with pytest.raises(psycopg.errors.ForeignKeyViolation), conn.transaction():
        conn.execute(insert_hold)

    conn.execute(
        """
        INSERT INTO idempotency_records (idempotency_key, action_type, payload_hash)
        VALUES ('test-key', 'place_payment_hold', 'hash')
        """
    )
    conn.execute(insert_hold)


def test_decision_needs_a_decider(conn: psycopg.Connection) -> None:
    add_request(conn, "a1", "MISSING_PO", None)
    with pytest.raises(psycopg.errors.CheckViolation):
        conn.execute("UPDATE approval_requests SET status = 'DECIDED', decision = 'APPROVE'")


@pytest.mark.parametrize(
    "statement",
    ["UPDATE audit_logs SET actor = 'x'", "DELETE FROM audit_logs", "TRUNCATE audit_logs"],
)
def test_audit_logs_are_append_only(conn: psycopg.Connection, statement: str) -> None:
    conn.execute("INSERT INTO audit_logs (thread_id, step_name, actor) VALUES ('t', 's', 'a')")
    with pytest.raises(psycopg.errors.RaiseException, match="append-only"):
        conn.execute(statement)


@pytest.fixture
def empty_schema_url() -> Iterator[str]:
    url, schema = os.environ["AGENT_DB_URL"], f"test_{uuid.uuid4().hex}"
    with psycopg.connect(url) as connection:
        connection.execute(f"CREATE SCHEMA {schema}")
    yield f"{url}?options=-csearch_path%3D{schema}"
    with psycopg.connect(url) as connection:
        connection.execute(f"DROP SCHEMA {schema} CASCADE")


def test_several_programs_start_at_once_on_a_new_database(empty_schema_url: str) -> None:
    async def start() -> None:
        async with open_checkpointer(empty_schema_url):
            pass

    async def start_all() -> None:
        await asyncio.gather(*(start() for _ in range(6)))

    asyncio.run(start_all())
