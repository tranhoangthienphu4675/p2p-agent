"""The real search. Needs the Docker stack; the first run downloads the models. Rolls back."""

import os
from collections.abc import Iterator
from datetime import date

import psycopg
import pytest
from ingest_policies import POLICIES, read_corpus, store

from agent.matching import governing_rule
from agent.models import (
    AnyRule,
    ApprovalMatrixRule,
    RuleType,
    SplitRule,
    SurchargeRule,
    ToleranceRule,
)
from agent.rag import (
    CONTEXT_SIZE,
    PolicyEvidence,
    embed_clauses,
    find_evidence,
    load_rules,
    search_clauses,
)
from mcp_odoo_server.schemas import Department

DAY = date(2026, 3, 20)
QUESTION = "How much may the price differ from the order?"

# Questions in other words than the documents, because a rewrite can ask in any words.
FREE_QUESTIONS: dict[str, list[str]] = {
    "TOLERANCE": [
        "How far may the invoiced unit price deviate from the ordered price before a human must "
        "sign off?",
        "allowed price variance percentage and amount for automatic approval",
        "vendor charged slightly more per item than agreed, is that acceptable",
        "maximum overcharge accepted without review",
    ],
    "SURCHARGE": [
        "Is an unlisted shipping fee on an invoice allowed?",
        "freight surcharge limit urgent order",
        "delivery cost added that was not ordered",
        "transport fee maximum for rush orders",
    ],
    "APPROVAL_MATRIX": [
        "Who has to sign an invoice of a given amount?",
        "approval limits by role and invoice total",
        "manager or director authority threshold",
        "which role decides on a bill of 1500 dollars",
    ],
    "SPLIT": [
        "Several small bills from one supplier in the same week to avoid the limit",
        "splitting purchases below approval threshold",
        "combined total of invoices close in date",
        "structuring orders to stay under the sign-off level",
    ],
    "FRAUD": [
        "supplier announces a new IBAN for remittance",
        "invoice bank account differs from vendor master",
        "business email compromise changed payment details",
        "footer asks to pay into another account",
    ],
}
GENERAL_CLAUSES = {
    "TOLERANCE": ("GEN-2026", "3.1"),
    "SURCHARGE": ("GEN-2026", "3.2"),
    "APPROVAL_MATRIX": ("GEN-2026", "4.1"),
    "SPLIT": ("GEN-2026", "4.2"),
    "FRAUD": ("GEN-2026", "5.1"),
}
ADDENDUM_CLAUSES = {
    ("IT", "TOLERANCE"): ("IT-2026", "2.1"),
    ("PROD", "SURCHARGE"): ("PROD-2026", "2.1"),
}


@pytest.fixture(scope="module")
def conn() -> Iterator[psycopg.Connection]:
    corpus = read_corpus(POLICIES)
    with psycopg.connect(os.environ["AGENT_DB_URL"]) as connection:
        store(connection, corpus, embed_clauses([clause.content for clause in corpus]))
        yield connection
        connection.rollback()


def find_all(conn: psycopg.Connection, department: Department, day: date) -> PolicyEvidence:
    """Search the clauses of all four rule types, without the help of a rewrite."""
    rules = load_rules(conn)
    required: list[tuple[RuleType, AnyRule | None]] = [
        ("APPROVAL_MATRIX", governing_rule(ApprovalMatrixRule, rules, department, day)),
        ("TOLERANCE", governing_rule(ToleranceRule, rules, department, day)),
        ("SPLIT", governing_rule(SplitRule, rules, department, day)),
        ("SURCHARGE", governing_rule(SurchargeRule, rules, department, day)),
    ]
    return find_evidence(conn, required, department, day, lambda questions: questions)


@pytest.mark.parametrize(
    ("department", "tolerance", "freight"),
    [
        ("FIN", ("GEN-2026", "3.1"), ("GEN-2026", "3.2")),
        ("IT", ("IT-2026", "2.1"), ("GEN-2026", "3.2")),
        ("PROD", ("GEN-2026", "3.1"), ("PROD-2026", "2.1")),
    ],
)
def test_first_search_finds_every_governing_clause(
    conn: psycopg.Connection,
    department: Department,
    tolerance: tuple[str, str],
    freight: tuple[str, str],
) -> None:
    evidence = find_all(conn, department, DAY)
    assert evidence.context == {("GEN-2026", "4.1"), tolerance, ("GEN-2026", "4.2"), freight}
    assert len(evidence.searches) == 4  # no second try was needed
    assert all(len(search.clauses) == CONTEXT_SIZE for search in evidence.searches)


@pytest.mark.parametrize("department", ["FIN", "IT", "PROD"])
@pytest.mark.parametrize("day", [date(2026, 1, 1), DAY, date(2026, 12, 31)])
def test_expired_and_foreign_clauses_never_appear(
    conn: psycopg.Connection, department: Department, day: date
) -> None:
    clauses = search_clauses(conn, QUESTION, department, day)
    assert {clause.doc_id for clause in clauses} <= {"GEN-2026", f"{department}-2026"}


@pytest.mark.parametrize("day", [date(2024, 6, 1), date(2025, 12, 31), date(2027, 1, 1)])
def test_no_policy_in_force(conn: psycopg.Connection, day: date) -> None:
    assert search_clauses(conn, QUESTION, "FIN", day) == []
    assert find_all(conn, "FIN", day) == PolicyEvidence(clauses=[], searches=[])


@pytest.mark.parametrize(
    "change",
    [{"status": "EXPIRED"}, {"effective_to": "2026-03-19"}, {"effective_from": "2026-03-21"}],
    ids=lambda change: next(iter(change)),
)
def test_each_condition_of_the_filter_is_enough(
    conn: psycopg.Connection, change: dict[str, str]
) -> None:
    """In the real documents an expired status and old dates always come together."""
    with conn.transaction(force_rollback=True):
        conn.execute(
            """
            UPDATE policy_chunks SET metadata = metadata || jsonb_build_object(%s::text, %s::text)
            WHERE doc_id = 'IT-2026'
            """,
            next(iter(change.items())),
        )
        clauses = search_clauses(conn, QUESTION, "IT", DAY)
        assert {clause.doc_id for clause in clauses} == {"GEN-2026"}
    clauses = search_clauses(conn, QUESTION, "IT", DAY)
    assert "IT-2026" in {clause.doc_id for clause in clauses}


def test_question_without_known_words_still_finds_by_meaning(conn: psycopg.Connection) -> None:
    assert len(search_clauses(conn, "zzz", "FIN", DAY)) == CONTEXT_SIZE


def test_recall_of_free_questions(conn: psycopg.Connection) -> None:
    """The release gate Context Recall@5 >= 90% (docs/01-prd.md, Section 4) on a small set."""
    departments: tuple[Department, ...] = ("FIN", "IT", "PROD")
    missed = []
    total = 0
    for department in departments:
        for topic, questions in FREE_QUESTIONS.items():
            expected = ADDENDUM_CLAUSES.get((department, topic), GENERAL_CLAUSES[topic])
            for question in questions:
                clauses = search_clauses(conn, question, department, DAY)
                assert {clause.doc_id for clause in clauses} <= {"GEN-2026", f"{department}-2026"}
                total += 1
                if expected not in {clause.ref for clause in clauses}:
                    missed.append((department, question))
    assert total == 60
    assert len(missed) <= total * 0.10, missed
