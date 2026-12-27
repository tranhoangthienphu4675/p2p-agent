"""Needs the Docker stack; the first run downloads the embedding model. Every test rolls back."""

import os
from collections.abc import Iterator

import psycopg
import pytest
from ingest_policies import POLICIES, Clause, read_corpus, store
from psycopg.rows import dict_row
from pydantic import TypeAdapter

from agent.models import AnyRule, PolicyRule
from agent.rag import embed_clauses


@pytest.fixture
def conn() -> Iterator[psycopg.Connection]:
    with psycopg.connect(os.environ["AGENT_DB_URL"]) as connection:
        yield connection
        connection.rollback()


@pytest.fixture(scope="module")
def corpus() -> list[Clause]:
    return read_corpus(POLICIES)


@pytest.fixture(scope="module")
def embeddings(corpus: list[Clause]) -> list[list[float]]:
    return embed_clauses([clause.content for clause in corpus])


def test_stored_corpus_can_be_read_back(
    conn: psycopg.Connection, corpus: list[Clause], embeddings: list[list[float]]
) -> None:
    store(conn, corpus, embeddings)
    chunks = conn.execute(
        """
        SELECT chunk_id, content, metadata->>'policy_type', metadata->>'section' FROM policy_chunks
        """
    ).fetchall()
    assert sorted(chunks) == sorted(
        (clause.chunk_id, clause.content, clause.policy_type, clause.section) for clause in corpus
    )

    rows = conn.cursor(row_factory=dict_row).execute("SELECT * FROM policy_rules").fetchall()
    rule: TypeAdapter[AnyRule] = TypeAdapter(PolicyRule)
    stored = {row["rule_id"]: rule.validate_python(row) for row in rows}
    assert stored == {clause.rule.rule_id: clause.rule for clause in corpus if clause.rule}


def test_storing_again_removes_old_clauses(
    conn: psycopg.Connection, corpus: list[Clause], embeddings: list[list[float]]
) -> None:
    store(conn, corpus, embeddings)
    store(conn, corpus[:1], embeddings[:1])
    assert conn.execute("SELECT chunk_id FROM policy_chunks").fetchall() == [(corpus[0].chunk_id,)]
    assert conn.execute("SELECT count(*) FROM policy_rules").fetchone() == (0,)


def test_failed_store_keeps_the_old_corpus(
    conn: psycopg.Connection, corpus: list[Clause], embeddings: list[list[float]]
) -> None:
    store(conn, corpus, embeddings)
    with pytest.raises(psycopg.errors.UniqueViolation), conn.transaction():
        store(conn, [corpus[0], corpus[0]], embeddings[:2])
    assert conn.execute("SELECT count(*) FROM policy_chunks").fetchone() == (len(corpus),)


def test_clause_that_the_model_would_cut_off_is_refused() -> None:
    with pytest.raises(ValueError, match="too long"):
        embed_clauses(["short", "price " * 600])
