"""The measurement of the search variants, with a prepared search and no database."""

from collections.abc import Sequence
from datetime import date
from fractions import Fraction
from typing import cast

import psycopg
import pytest
from ablate_search import DATE_FILTER, RETRIEVAL, Bench, Need, free_needs, measure, to_table
from metrics import is_in_force
from report import load_policies

from agent.rag import PolicyClause
from mcp_odoo_server.schemas import Department

POLICIES = load_policies()
NO_CONNECTION = cast(psycopg.Connection, None)
DAY = date(2026, 3, 20)


class Prepared:
    """Each question returns the clauses that are listed for it."""

    def __init__(self, **answers: Sequence[str]) -> None:
        self.answers = answers
        self.asked: list[str] = []

    def __call__(
        self, conn: psycopg.Connection, question: str, department: Department, day: date
    ) -> list[PolicyClause]:
        self.asked.append(question)
        names = [name.split() for name in self.answers[question]]
        return [PolicyClause(doc_id=doc, clause_id=clause, content="") for doc, clause in names]


def need(*questions: str, expected: str, day: date = DAY) -> Need:
    return Need(questions, "FIN", day, (expected,))


def no_rewrite(questions: Sequence[str]) -> Sequence[str]:
    raise AssertionError("no second try expected")


def test_what_is_measured() -> None:
    search = Prepared(
        first=["GEN-2026 3.1", "GEN-2025 3.1"],
        third=["IT-2026 2.1", "GEN-2026 4.1", "GEN-2026 3.2"],
    )
    bench = Bench(NO_CONNECTION, search, POLICIES)
    outcome = measure(
        bench,
        [
            need("first", expected="GEN-2026 3.1"),
            need("first", "third", expected="GEN-2026 3.2"),
            need("first", expected="GEN-2026 4.1"),
        ],
    )
    assert outcome.ranks == [1, 3, None]
    assert (outcome.recall.count, outcome.first.count) == (2, 1)
    assert outcome.mean_reciprocal_rank == Fraction(4, 9)
    # GEN-2025 is expired in all three, and IT-2026 is not for this department.
    assert (outcome.expired.count, outcome.expired.total) == (4, 9)
    rows = {"Prepared": (bench, outcome)}
    assert to_table(rows, RETRIEVAL)[-1].startswith(
        "| Prepared | 66.7% (2/3) | 33.3% (1/3) | 0.444"
    )
    assert to_table(rows, DATE_FILTER)[-1].startswith("| Prepared | 44.4% (4/9) | 66.7% (2/3) |")


def test_equal_searches_run_once() -> None:
    search = Prepared(same=["GEN-2026 3.1"])
    bench = Bench(NO_CONNECTION, search, POLICIES)
    days = [DAY, date(2026, 12, 31), date(2025, 6, 1)]  # another policy is in force in 2025
    measure(bench, [need("same", expected="GEN-2026 3.1", day=day) for day in days])
    assert len(search.asked) == len(bench.seconds) == 2


def test_a_missing_clause_gets_one_second_try() -> None:
    search = Prepared(bad=["GEN-2026 4.1"], better=["GEN-2026 4.1", "GEN-2026 3.1"])
    bench = Bench(NO_CONNECTION, search, POLICIES)
    missing = need("bad", expected="GEN-2026 3.1")
    assert measure(bench, [missing]).ranks == [None]
    outcome = measure(bench, [missing], lambda questions: ["better"])
    assert (outcome.ranks, outcome.second_tries) == ([2], 1)


@pytest.mark.parametrize("expected", ["GEN-2026 4.1", "GEN-2026 3.3"])
def test_no_second_try_if_the_workflow_would_not_miss_anything(expected: str) -> None:
    """Clause 4.1 is found. Clause 3.3 sets no rule, so the workflow never looks for it."""
    bench = Bench(NO_CONNECTION, Prepared(question=["GEN-2026 4.1"]), POLICIES)
    assert measure(bench, [need("question", expected=expected)], no_rewrite).second_tries == 0


def test_the_free_questions_have_an_answer_in_force() -> None:
    needs = free_needs()
    assert len(needs) == 60
    for item in needs:
        (name,) = item.expected
        doc_id, clause_id = name.split()
        clause = PolicyClause(doc_id=doc_id, clause_id=clause_id, content="")
        assert is_in_force(clause, item.department, item.day, POLICIES)
