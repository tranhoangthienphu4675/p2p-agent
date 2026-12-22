"""Needs the running Docker stack and scripts/init_agent_db.sql. Every test rolls back."""

import os
from collections.abc import Iterator

import psycopg
import pytest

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
