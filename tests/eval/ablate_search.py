"""Ablations 1 and 2: what every part of the policy search adds (docs/05-eval-spec.md, Section 3).

    PYTHONPATH=scripts uv run --env-file .env python tests/eval/ablate_search.py

It reads the golden orders from Odoo and writes nothing there. The policies go to a temporary
schema. Gemini is only asked to rewrite the questions that found nothing.
"""

import os
import sys
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from fractions import Fraction
from statistics import median
from time import perf_counter

import psycopg
from free_questions import FREE_QUESTIONS, expected_clause
from metrics import Policies, Share, is_in_force, rank, share
from report import OFFICIAL, figure, load_policies, table
from run_eval import STORED_ANSWERS, WORKERS, rules_as_printed
from sandbox import temporary_agent_db
from seed_fatura_to_odoo import MANIFEST

from agent.providers import GeminiProvider
from agent.rag import (
    CONTEXT_SIZE,
    PolicyClause,
    PolicySearch,
    Rewrite,
    fuse,
    load_rules,
    question_for,
    rank_clauses,
    rewrite_with,
    search_clauses,
)
from golden.models import Case, Manifest
from mcp_odoo_server.odoo_client import OdooClient
from mcp_odoo_server.schemas import Department

DEPARTMENTS: tuple[Department, ...] = ("FIN", "IT", "PROD")
DAY = date(2026, 3, 20)  # of the free questions

Search = Callable[[psycopg.Connection, str, Department, date], list[PolicyClause]]


@dataclass(frozen=True)
class Need:
    """The clauses that one invoice, or one free question, has to find."""

    questions: tuple[str, ...]
    department: Department
    day: date
    expected: tuple[str, ...]


# --- The variants ---


def by_meaning(
    conn: psycopg.Connection, question: str, department: Department, day: date
) -> list[PolicyClause]:
    meaning, _ = rank_clauses(conn, question, department, day)
    return meaning[:CONTEXT_SIZE]


def fused(
    conn: psycopg.Connection, question: str, department: Department, day: date
) -> list[PolicyClause]:
    return fuse(rank_clauses(conn, question, department, day))[:CONTEXT_SIZE]


# Changes the data and not the search, so that the rest is exactly the search of the workflow.
FILTER_OFF = """
    UPDATE policy_chunks SET metadata = metadata ||
    '{"status": "ACTIVE", "effective_from": "1900-01-01", "effective_to": "9999-12-31"}'
"""


# --- The measurement ---


@dataclass
class Bench:
    """One variant. Equal searches run once: of the date, only the documents in force matter."""

    conn: psycopg.Connection
    search: Search
    policies: Policies
    seconds: list[float] = field(default_factory=list)
    _known: dict[tuple[object, ...], list[PolicyClause]] = field(default_factory=dict)

    def find(self, question: str, need: Need) -> PolicySearch:
        documents = (clause.document for clause in self.policies.values())
        in_force = {
            item.doc_id
            for item in documents
            if item.effective_from <= need.day <= item.effective_to
        }
        key = (question, need.department, frozenset(in_force))
        if key not in self._known:
            start = perf_counter()
            self._known[key] = self.search(self.conn, question, need.department, need.day)
            self.seconds.append(perf_counter() - start)
        return PolicySearch(rule_id="any", question=question, clauses=self._known[key])


@dataclass(frozen=True)
class Outcome:
    ranks: list[int | None]  # of every expected clause, from 1
    expired: Share  # of the clauses that were returned
    second_tries: int

    @property
    def recall(self) -> Share:
        return share(rank is not None for rank in self.ranks)

    @property
    def first(self) -> Share:
        return share(rank == 1 for rank in self.ranks)

    @property
    def mean_reciprocal_rank(self) -> Fraction:
        return sum((Fraction(1, rank) for rank in self.ranks if rank), Fraction(0)) / len(
            self.ranks
        )


def measure(bench: Bench, needs: Sequence[Need], rewrite: Rewrite | None = None) -> Outcome:
    """With `rewrite`, a missing clause gets the second try of the workflow."""
    ranks, in_force, second_tries = [], [], 0
    for need in needs:
        searches = [bench.find(question, need) for question in need.questions]
        # The workflow only searches for clauses with a rule, so only those can be missing there.
        missing = [
            name
            for name in need.expected
            if rank(name, searches) is None and bench.policies[name].rule
        ]
        if rewrite and missing:
            second_tries += 1
            searches += [bench.find(question, need) for question in rewrite(need.questions)]
        ranks += [rank(name, searches) for name in need.expected]
        in_force += [
            is_in_force(clause, need.department, need.day, bench.policies)
            for search in searches
            for clause in search.clauses
        ]
    return Outcome(ranks, share(not valid for valid in in_force), second_tries)


# --- The questions ---


def golden_needs(
    cases: Sequence[Case], odoo: OdooClient, conn: psycopg.Connection
) -> dict[str, Need]:
    """By case. The questions are those of the workflow for an invoice that was read right."""
    rules = load_rules(conn)

    def need(case: Case) -> Need:
        required = rules_as_printed(case, odoo, rules)
        department = case.odoo.department
        return Need(
            questions=tuple(question_for(rule, department) for _, rule in required if rule),
            department=department,
            day=case.truth.invoice_date,
            expected=tuple(case.clauses),
        )

    searched = [case for case in cases if case.clauses]
    with ThreadPoolExecutor(WORKERS) as pool:
        found = list(pool.map(need, searched))
    return {case.case_id: item for case, item in zip(searched, found, strict=True)}


def free_needs() -> list[Need]:
    return [
        Need((question,), department, DAY, (" ".join(expected_clause(topic, department)),))
        for department in DEPARTMENTS
        for topic, questions in FREE_QUESTIONS.items()
        for question in questions
    ]


# --- The tables ---


Rows = Mapping[str, tuple[Bench, Outcome]]  # by the name of the variant

_COLUMNS: dict[str, Callable[[Bench, Outcome], str]] = {
    "Recall@5": lambda _, outcome: str(figure("", outcome.recall)),
    "Right clause first": lambda _, outcome: str(figure("", outcome.first)),
    "MRR": lambda _, outcome: f"{float(outcome.mean_reciprocal_rank):.3f}",
    "Expired clauses": lambda _, outcome: str(figure("", outcome.expired)),
    "Second tries": lambda _, outcome: str(outcome.second_tries),
    "Median time": lambda bench, _: f"{median(bench.seconds) * 1000:.0f} ms",
}
RETRIEVAL = ["Recall@5", "Right clause first", "MRR", "Second tries", "Median time"]
DATE_FILTER = ["Expired clauses", "Recall@5", "Right clause first", "MRR"]


def to_table(rows: Rows, columns: Sequence[str]) -> list[str]:
    cells = [[name, *(_COLUMNS[column](*row) for column in columns)] for name, row in rows.items()]
    return table(["Search", *columns], cells)


def main() -> int:
    cases = Manifest.model_validate_json(MANIFEST.read_text("utf-8")).cases
    policies = load_policies()
    provider = GeminiProvider(cache_dir=STORED_ANSWERS, max_calls=100, max_tokens=100_000)
    rewrite = rewrite_with(provider)
    with (
        temporary_agent_db(os.environ["AGENT_DB_URL"]) as agent_db_url,
        psycopg.connect(agent_db_url) as conn,
    ):
        golden = golden_needs(cases, OdooClient.from_env(), conn)
        conflicts = [golden[case.case_id] for case in cases if case.scenario == "S7"]
        sets = {"Golden cases": list(golden.values()), "Free questions": free_needs()}
        search_clauses(conn, "Load the models.", "FIN", DAY)  # before the clock starts

        dense, hybrid = Bench(conn, by_meaning, policies), Bench(conn, fused, policies)
        full = Bench(conn, search_clauses, policies)
        parts = {
            name: {
                "Vector only": (dense, measure(dense, needs)),
                "Vector + full text (RRF)": (hybrid, measure(hybrid, needs)),
                "Vector + full text + reranker": (full, measure(full, needs)),
                "The workflow: all of it + corrective loop": (full, measure(full, needs, rewrite)),
                "Vector only + corrective loop": (dense, measure(dense, needs, rewrite)),
            }
            for name, needs in sets.items()
        }
        if any(call.status == "FAILED" for call in provider.calls):
            print("Gemini did not answer, so the corrective loop was not measured. Try again.")
            return 1

        sets = {"The 4 cases with conflicting policies (S7)": conflicts} | sets
        with_filter = {name: measure(full, needs) for name, needs in sets.items()}
        conn.execute(FILTER_OFF)
        no_filter = Bench(conn, search_clauses, policies)
        dates = {
            name: {
                "With the filter (the workflow)": (full, with_filter[name]),
                "Without the filter": (no_filter, measure(no_filter, needs)),
            }
            for name, needs in sets.items()
        }

    questions = {
        (question, need.department) for need in golden.values() for question in need.questions
    }
    about = [
        f"Measured on {datetime.now(UTC):%Y-%m-%d} by `tests/eval/ablate_search.py`, as defined in"
        " `docs/05-eval-spec.md`, Section 3.",
        "",
        f"- **Policies:** {len(policies)} clauses. {_count_in_force(policies)} of them are in force"
        " for one department.",
        f"- **Golden cases:** {len(golden)} invoices that need a policy. They lead to only"
        f" {len(questions)} different questions.",
        f"- **Free questions:** {len(sets['Free questions'])} searches,"
        f" {len(sets['Free questions']) // len(DEPARTMENTS)} questions for {len(DEPARTMENTS)}"
        " departments.",
    ]
    second = "- **Second try:** costs one more model call, which is not part of the median time."
    write(
        "ablation_1_retrieval.md", "Ablation 1: Policy Search", [*about, second], parts, RETRIEVAL
    )
    title = "Ablation 2: Filter for Policies in Force"
    write("ablation_2_date_filter.md", title, about, dates, DATE_FILTER)
    return 0


def _count_in_force(policies: Policies) -> str:
    counts = [
        sum(
            clause.document.status == "ACTIVE"
            and clause.document.effective_from <= DAY <= clause.document.effective_to
            and clause.document.department in ("ALL", department)
            for clause in policies.values()
        )
        for department in DEPARTMENTS
    ]
    return f"{min(counts)} to {max(counts)}"


def write(
    name: str, title: str, about: list[str], parts: Mapping[str, Rows], columns: Sequence[str]
) -> None:
    lines = [f"# {title}", "", *about]
    for heading, rows in parts.items():
        lines += ["", f"## {heading}", "", *to_table(rows, columns)]
    path = OFFICIAL / name
    path.write_text("\n".join([*lines, ""]), "utf-8")
    print(path)


if __name__ == "__main__":
    sys.exit(main())
