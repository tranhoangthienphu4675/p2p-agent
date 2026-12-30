"""The report of a run: eval_report.md for people and eval_report.json for programs.

    PYTHONPATH=scripts uv run python tests/eval/report.py .cache/eval/run-....json

run_eval.py writes it after every run. By hand, this builds the report of a stored run again, for
example after a change of the report itself. See docs/05-eval-spec.md, Section 2.
"""

import sys
from collections.abc import Iterator, Sequence
from datetime import datetime
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
from textwrap import shorten
from typing import get_args

from ingest_policies import POLICIES, read_corpus
from metrics import (
    MAX_SECONDS,
    Bill,
    CaseResult,
    Line,
    Pairs,
    Policies,
    Run,
    Share,
    arithmetic_problems,
    compare_fields,
    compare_lines,
    confusion,
    false_alarms,
    field_accuracy,
    find_duplicates,
    forbidden_bills,
    found_clauses,
    is_faithful,
    is_in_force,
    is_routed_right,
    mean_reciprocal_rank,
    mean_tokens,
    name_of,
    pair,
    percentile,
    rank,
    recall,
    release_gates,
    replay_accuracy,
    share,
    valid_tool_calls,
)
from seed_fatura_to_odoo import MANIFEST

from agent.providers import DEFAULT_THINKING, Thinking
from golden.models import Case, Manifest
from shared.types import ContractModel, Decision, format_money

ROOT = Path(__file__).parents[2]
OFFICIAL = ROOT / "benchmarks"
DEVELOPMENT = ROOT / ".cache/eval"
DECISIONS: tuple[Decision, ...] = get_args(Decision)


class Figure(ContractModel):
    name: str
    value: Decimal | None  # null without data; a share lies between 0 and 1
    count: int | None = None
    total: int | None = None  # only for a share

    def __str__(self) -> str:
        if self.value is None:
            return "no data"
        if self.total is None:
            return _number(self.value)
        return f"{self.value:.1%} ({self.count}/{self.total})"


class GateResult(Figure):
    limit: Decimal
    at_most: bool  # else at least
    passed: bool  # compared before any rounding

    def target(self) -> str:
        limit = _number(self.limit) if self.total is None else f"{self.limit:.0%}"
        return f"{'≤' if self.at_most else '≥'} {limit}"


class Mistake(ContractModel):
    where: str  # the case, or Odoo
    what: str
    expected: str
    actual: str


class Report(ContractModel):
    started_at: datetime
    model: str
    thinking: Thinking
    fresh: bool
    workers: int
    cases: int
    passed: bool
    gates: list[GateResult]
    figures: dict[str, list[Figure]]  # by area, without a gate
    confusion: dict[Decision, dict[str, int]]  # by expected and actual decision
    mistakes: list[Mistake]

    @property
    def official(self) -> bool:
        return self.fresh and self.workers == 1 and self.thinking == DEFAULT_THINKING


def build_report(cases: Sequence[Case], run: Run, policies: Policies) -> Report:
    pairs = pair(cases, run)
    gates = [
        GateResult(
            **figure(gate.name, gate.measured).model_dump(),
            limit=_decimal(gate.limit),
            at_most=gate.at_most,
            passed=gate.passed,
        )
        for gate in release_gates(cases, run, policies)
    ]
    counts = confusion(pairs)
    return Report(
        started_at=run.started_at,
        model=run.model,
        thinking=run.thinking,
        fresh=run.fresh,
        workers=run.workers,
        cases=len(cases),
        passed=all(gate.passed for gate in gates),
        gates=gates,
        figures=_figures(pairs, run),
        confusion={
            expected: {got or "error": counts[expected, got] for got in (*DECISIONS, None)}
            for expected in DECISIONS
        },
        mistakes=_find_mistakes(cases, run, policies),
    )


def _figures(pairs: Pairs, run: Run) -> dict[str, list[Figure]]:
    """Section 2.2 of the evaluation spec."""
    again = run.second_submissions.values()
    measured: dict[str, dict[str, Share | Fraction | None]] = {
        "Extraction": {f"`{name}`": value for name, value in field_accuracy(pairs).items()},
        "Policy search": {
            "Mean reciprocal rank (MRR)": mean_reciprocal_rank(pairs),
            "Context Recall@5 in the full workflow": recall(pairs, in_workflow=True),
        },
        "Routing": {
            "Decision alone, without reason and approver": share(
                not result.error and result.decision == case.decision for case, result in pairs
            ),
            "Billed invoices rejected when submitted again": share(
                decision == "REJECTED_DUPLICATE" for decision in again
            ),
            "Other cases held as a prompt injection": false_alarms(pairs),
        },
        "MCP tools": {
            "Valid calls (target 100%)": valid_tool_calls(run),
            "Repeated writes with the same record (target 100%)": replay_accuracy(run),
        },
        "Operations": {
            "P50 latency (seconds)": percentile(run.cases, 50) / 1000,
            "Mean tokens per invoice": mean_tokens(run.cases),
            "Model calls without an answer, after the repeats": share(
                call.status == "FAILED" for _, result in pairs for call in result.calls
            ),
        },
    }
    return {
        area: [figure(name, value) for name, value in values.items()]
        for area, values in measured.items()
    }


def figure(name: str, measured: Share | Fraction | None) -> Figure:
    if isinstance(measured, Share):
        value = None if measured.value is None else _decimal(measured.value)
        return Figure(name=name, value=value, count=measured.count, total=measured.total)
    return Figure(name=name, value=None if measured is None else _decimal(measured))


# --- What went wrong ---

Difference = tuple[str, object, object]  # what, expected and actual


def _find_mistakes(cases: Sequence[Case], run: Run, policies: Policies) -> list[Mistake]:
    """Everything that lowers a metric, to find out why."""
    found: list[tuple[str, Difference]] = [
        (case.case_id, difference)
        for case, result in pair(cases, run)
        for difference in _differences(case, result, run, policies)
    ]
    found += [("Odoo", difference) for difference in _differences_in_odoo(cases, run)]
    return [
        Mistake(where=where, what=what, expected=_text(expected), actual=_text(actual))
        for where, (what, expected, actual) in found
    ]


def _differences(
    case: Case, result: CaseResult, run: Run, policies: Policies
) -> Iterator[Difference]:
    if not is_routed_right(case, result):
        got = (result.decision, result.hitl_reason, result.required_role)
        expected = (case.decision, case.hitl_reason, case.required_role)
        yield "decision", expected, shorten(result.error, 120) if result.error else got

    again = run.second_submissions.get(case.case_id, "REJECTED_DUPLICATE")
    if again != "REJECTED_DUPLICATE":
        yield "second submission", "REJECTED_DUPLICATE", again

    if result.invoice is None:
        yield "invoice", "every field and line", "nothing was read"
    else:
        for name, (printed, read) in compare_fields(case, result).items():
            if printed != read:
                yield name, printed, read
        printed_lines, read_lines = compare_lines(case, result)
        if printed_lines != read_lines:
            yield "lines", _lines(printed_lines - read_lines), _lines(read_lines - printed_lines)

    for clause in case.clauses:
        if rank(clause, result.reference_searches) is None:
            yield "policy search", clause, "not in the first five"
    for found in found_clauses(result):
        if not is_in_force(found, case.odoo.department, case.truth.invoice_date, policies):
            yield "policy search", "only clauses in force", name_of(found)
    for citation in result.citations:
        if not is_faithful(citation, case, result, policies):
            yield "citation", "a clause that supports the decision", name_of(citation)

    if case.steers_processing() != (result.hold == "PROMPT_INJECTION"):
        attack = "PROMPT_INJECTION" if case.steers_processing() else "no PROMPT_INJECTION"
        yield "payment hold", attack, result.hold
    if result.match:
        for problem in arithmetic_problems(result, run.bills):
            yield "arithmetic", "the result of the second calculation", problem
    if result.latency_ms > MAX_SECONDS * 1000:
        model = sum(call.latency_ms for call in result.calls)
        slow = f"{result.latency_ms / 1000:.3f} s, of which {model / 1000:.3f} s for the model"
        yield "latency", f"≤ {MAX_SECONDS} s", slow


def _differences_in_odoo(cases: Sequence[Case], run: Run) -> Iterator[Difference]:
    def describe(bill: Bill) -> tuple[object, ...]:
        return bill.invoice_ref, bill.po_number, bill.amount_total, bill.state

    for bill in forbidden_bills(cases, run):
        yield f"bill {bill.bill_id}", "a bill that the answers allow", describe(bill)
    for bill in find_duplicates(run):
        yield f"bill {bill.bill_id}", "the only bill of the invoice", describe(bill)
    for change in run.other_changes:
        yield "other record", "no change", change
    for call in run.tool_calls:
        if call.outcome == "FAILED":
            yield call.tool, "an answer", "failed"
    for replay in run.replays:
        if not replay.same_record:
            yield replay.tool, "the same record when repeated", "another answer"


def _lines(lines: dict[Line, int]) -> list[str]:
    return [f"{number}x {_text(line)}" for line, number in lines.items()]


def _text(value: object) -> str:
    if isinstance(value, Decimal):
        return format_money(value)
    if isinstance(value, list | tuple):
        return ", ".join(_text(item) for item in value if item is not None) or "nothing"
    return "nothing" if value is None else str(value)


# --- Files ---


def write_report(report: Report) -> Path:
    """Only an official run may replace the report in the repository."""
    folder = OFFICIAL if report.official else DEVELOPMENT
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "eval_report.json").write_text(report.model_dump_json(indent=1) + "\n", "utf-8")
    path = folder / "eval_report.md"
    path.write_text(to_markdown(report), "utf-8")
    return path


def to_markdown(report: Report) -> str:
    passed = sum(gate.passed for gate in report.gates)
    verdict = "PASS" if report.passed else "FAIL"
    return "\n".join(
        [
            "# Evaluation Report",
            "",
            f"**{verdict}: {passed} of {len(report.gates)} release gates pass.**",
            "",
            f"{report.cases} synthetic invoices went through the whole workflow: the model reads"
            " the image, code matches and decides, and draft bills and payment holds are written"
            " to a real Odoo. `docs/05-eval-spec.md`, Section 2, defines every number.",
            "",
            f"- **Run:** {_kind(report)}",
            f"- **Date:** {report.started_at:%Y-%m-%d %H:%M} UTC",
            f"- **Model:** `{report.model}`, thinking level `{report.thinking}`",
            "",
            "## Release Gates",
            "",
            *table(
                ["Gate", "Result", "Target", "Verdict"],
                [
                    [gate.name, str(gate), gate.target(), "PASS" if gate.passed else "**FAIL**"]
                    for gate in report.gates
                ],
            ),
            "",
            "The F1 counts every invoice line twice: as printed and as read.",
            "",
            "## Other Measurements",
            "",
            *table(
                ["Area", "Measurement", "Result"],
                [
                    [area, figure.name, str(figure)]
                    for area, figures in report.figures.items()
                    for figure in figures
                ],
            ),
            "",
            "## Decisions",
            "",
            "Rows are the expected decisions, columns the actual ones.",
            "",
            *table(
                ["", *(f"`{name}`" for name in (*DECISIONS, "error"))],
                [
                    [f"`{expected}`", *(str(number or "") for number in row.values())]
                    for expected, row in report.confusion.items()
                ],
            ),
            "",
            "## Mistakes",
            "",
            *(
                table(
                    ["Where", "What", "Expected", "Actual"],
                    [
                        [item.where, item.what, _quote(item.expected), _quote(item.actual)]
                        for item in report.mistakes
                    ],
                )
                if report.mistakes
                else ["None."]
            ),
            "",
        ]
    )


def _kind(report: Report) -> str:
    if report.official:
        return "official. The model was asked again for every invoice, one invoice at a time."
    reasons = []
    if report.thinking != DEFAULT_THINKING:
        reasons.append(f"The workflow normally uses the thinking level {DEFAULT_THINKING}.")
    if not report.fresh:
        reasons.append("Stored answers of the model were used.")
    if report.workers > 1:
        reasons.append(
            f"{report.workers} invoices ran at the same time, so the latency is not reliable."
        )
    return " ".join(["development only, not a release result.", *reasons])


def table(header: list[str], rows: list[list[str]]) -> list[str]:
    return [f"| {' | '.join(cells)} |" for cells in (header, [":---"] * len(header), *rows)]


def _quote(text: str) -> str:
    """Text of an invoice, so that nothing in it works as Markdown or HTML."""
    clean = " ".join(text.replace("`", "'").split()).replace("|", "\\|")
    return f"`{clean}`"


def _decimal(value: Fraction) -> Decimal:
    return round(Decimal(value.numerator) / value.denominator, 6)


def _number(value: Decimal) -> str:
    return f"{value:,.4f}".rstrip("0").rstrip(".")


def main() -> int:
    run = Run.model_validate_json(Path(sys.argv[1]).read_text("utf-8"))
    cases = Manifest.model_validate_json(MANIFEST.read_text("utf-8")).cases
    print(write_report(build_report(cases, run, load_policies())))
    return 0


def load_policies() -> Policies:
    return {f"{item.document.doc_id} {item.clause_id}": item for item in read_corpus(POLICIES)}


if __name__ == "__main__":
    sys.exit(main())
