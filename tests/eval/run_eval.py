"""Run the golden invoices through the whole workflow and measure the release gates.

    PYTHONPATH=scripts uv run --env-file .env python tests/eval/run_eval.py [--stored-answers]

It sends the synthetic invoice images to Google and needs the Docker stack with the golden data.
It creates draft bills and payment holds in Odoo and removes them at the end. The rows of agent_db
go to a temporary schema. An official run writes its report to benchmarks/, any other run to
.cache/eval/. See docs/05-eval-spec.md, Section 2.
"""

import argparse
import asyncio
import logging
import os
import shutil
import sys
import tempfile
import uuid
from collections.abc import Awaitable, Callable, Iterable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from time import monotonic, perf_counter, sleep
from typing import Any, Protocol, get_args

import psycopg
from mcp import Client
from metrics import CaseResult, Replay, Run, ToolCall
from report import build_report, load_policies, write_report
from sandbox import compare, remove_writes, take_snapshot, temporary_agent_db
from seed_fatura_to_odoo import MANIFEST, verify_case
from truth import map_to_order, read_invoice

from agent.extractor import mapped_lines
from agent.graph import State, Workflow, open_checkpointer, process_invoice
from agent.matching import match_invoice, required_rules
from agent.models import AnyRule, RuleType
from agent.odoo_tools import OdooTools
from agent.providers import (
    DEFAULT_MODEL,
    DEFAULT_THINKING,
    Document,
    GeminiProvider,
    ModelProvider,
    ModelReply,
    ModelRequest,
    Thinking,
)
from agent.rag import Citation, PolicySearch, find_evidence, load_rules, rewrite_with
from golden.models import Case, Manifest
from mcp_odoo_server.errors import ToolFailure
from mcp_odoo_server.odoo_client import OdooClient
from mcp_odoo_server.reads import (
    get_purchase_order,
    get_vendor_profile,
    list_existing_bills,
    list_goods_receipts,
)
from mcp_odoo_server.schemas import DraftBillResult, HoldResult
from mcp_odoo_server.server import build_server
from shared.types import ContractModel

ROOT = Path(__file__).parents[2]
IMAGES = ROOT / "data/golden/images"
STORED_ANSWERS = ROOT / ".cache/llm"
RUNS = ROOT / ".cache/eval"
# Seconds between two calls. 15 per minute are allowed, and the provider repeats some by itself.
FREE_TIER_DELAY = 6.0
WORKERS = 4  # for everything that is not measured
MAX_UNANSWERED = 5  # invoices in a row; every further one would only use up the free quota


# --- The model ---


class Model(Protocol):
    """The model for one invoice. The workflow asks for a new provider in every step."""

    waited: float  # seconds, only to keep the rate limit

    def __call__(self, max_calls: int, max_tokens: int) -> ModelProvider: ...


class RateLimit:
    """Free API tiers refuse more than a few calls per minute."""

    def __init__(self, delay: float) -> None:
        self._delay = delay
        self._next = 0.0
        self._lock = Lock()

    def wait(self) -> float:
        with self._lock:
            pause = max(0.0, self._next - monotonic())
            self._next = monotonic() + pause + self._delay
        sleep(pause)
        return pause


class Gemini:
    def __init__(
        self, limit: RateLimit, answers: Path, thinking: Thinking = DEFAULT_THINKING
    ) -> None:
        self.waited = 0.0
        self.answers = answers
        self.thinking = thinking
        self._limit = limit

    def __call__(self, max_calls: int, max_tokens: int) -> ModelProvider:
        return PatientGemini(self, max_calls, max_tokens)

    def wait(self) -> None:
        self.waited += self._limit.wait()


class PatientGemini(GeminiProvider):
    """Waits before a call and not inside it, so that the recorded latency is the real one."""

    def __init__(self, model: Gemini, max_calls: int, max_tokens: int) -> None:
        super().__init__(
            thinking=model.thinking,
            max_calls=max_calls,
            max_tokens=max_tokens,
            cache_dir=model.answers,
        )
        self._gemini = model

    def _reply(self, request: ModelRequest) -> ModelReply:
        path = self._cache_path(request)
        if path is None or not path.exists():
            self._gemini.wait()
        return super()._reply(request)


# --- The tools ---


@dataclass(frozen=True)
class Write:
    tool: str
    arguments: dict[str, Any]
    result: DraftBillResult | HoldResult


class RecordedTools(OdooTools):
    """Keeps every call for the metrics, and every write to send it again later."""

    def __init__(self, client: Client) -> None:
        super().__init__(client)
        self.calls: list[ToolCall] = []
        self.writes: list[Write] = []

    async def _call[T: ContractModel](self, tool: str, output: type[T], **arguments: Any) -> T:
        try:
            result = await super()._call(tool, output, **arguments)
        except Exception as error:
            refused = isinstance(error, ToolFailure) and not error.code.startswith("ODOO_RPC")
            self.calls.append(ToolCall(tool=tool, outcome="REFUSED" if refused else "FAILED"))
            raise
        self.calls.append(ToolCall(tool=tool, outcome="OK"))
        if isinstance(result, DraftBillResult | HoldResult):
            self.writes.append(Write(tool, arguments, result))
        return result

    async def send_again(self, write: Write, odoo: OdooClient) -> Replay:
        """The answer must name the same record, and Odoo must have no new one with its key."""
        key = write.arguments["idempotency_key"]
        before = await asyncio.to_thread(_count_records, odoo, key)
        try:
            again = await self._call(write.tool, type(write.result), **write.arguments)
        except ToolFailure:
            return Replay(tool=write.tool, same_record=False)
        same = again == write.result.model_copy(update={"replayed": True})
        after = await asyncio.to_thread(_count_records, odoo, key)
        return Replay(tool=write.tool, same_record=same and before == after)


def _count_records(odoo: OdooClient, key: str) -> list[int]:
    texts = {"account.move": "narration", "mail.message": "body", "mail.activity": "note"}
    return [
        odoo.execute(model, "search_count", [[field, "ilike", key]])
        for model, field in texts.items()
    ]


# --- The run ---


class NoAnswers(Exception):
    """The provider has an outage, or the free quota of the day is used up."""


async def evaluate(
    cases: Sequence[Case],
    odoo: OdooClient,
    agent_db_url: str,
    model_for: Callable[[Case], Model],
    *,
    model_name: str,
    thinking: Thinking,
    fresh: bool,
    workers: int = 1,
) -> Run:
    """Process every invoice, submit the billed ones again, and send every write again.

    What the run writes to Odoo stays there: remove_writes deletes it. An outage ends
    the run with a group of errors that contains NoAnswers.
    """
    started_at = datetime.now(UTC)
    before = await asyncio.to_thread(take_snapshot, odoo)

    # First, because the bills of the run would change the result. It also loads the search models,
    # which a running service has done before its first invoice.
    async def search(case: Case) -> list[PolicySearch]:
        return await asyncio.to_thread(
            search_as_printed, case, odoo, agent_db_url, model_for(case)(1, 10_000)
        )

    references = await _in_parallel(search, [case for case in cases if case.clauses], WORKERS)
    searches = {
        case.case_id: found
        for case, found in zip((c for c in cases if c.clauses), references, strict=True)
    }

    async with (
        Client(build_server(odoo, agent_db_url)) as client,
        open_checkpointer(agent_db_url) as checkpointer,
    ):
        unanswered = 0

        async def process(case: Case) -> tuple[CaseResult, RecordedTools]:
            nonlocal unanswered
            tools, model = RecordedTools(client), model_for(case)
            graph = Workflow(tools, agent_db_url, model).compile(checkpointer)
            image = Document((IMAGES / f"{case.case_id}.jpg").read_bytes(), "image/jpeg")
            thread_id, state, error = str(uuid.uuid4()), State(), None
            start = perf_counter()
            try:
                state = await process_invoice(graph, thread_id, image)
            except Exception as crash:  # one invoice that fails, and not the end of the run
                error = f"{type(crash).__name__}: {crash}"
            seconds = perf_counter() - start - model.waited
            citations = await asyncio.to_thread(_find_citations, agent_db_url, thread_id, tools)
            result = _to_result(case, state, tools, seconds, citations, error)
            result.reference_searches = searches.get(case.case_id, [])
            print(f"{case.case_id}  {result.decision or result.error}", flush=True)
            refused = any(call.status == "FAILED" for call in result.calls)
            unanswered = unanswered + 1 if refused else 0
            if unanswered == MAX_UNANSWERED:
                raise NoAnswers
            return result, tools

        first = await _in_parallel(process, cases, workers)
        billed = [
            case
            for case, (_, tools) in zip(cases, first, strict=True)
            if any(isinstance(write.result, DraftBillResult) for write in tools.writes)
        ]
        print(f"submitting {len(billed)} billed invoices again", flush=True)
        second = await _in_parallel(process, billed, WORKERS)

        used = [tools for _, tools in (*first, *second)]
        sender = RecordedTools(client)
        print("sending every write again", flush=True)
        replays = await _in_parallel(
            lambda write: sender.send_again(write, odoo),
            [write for tools in used for write in tools.writes],
            WORKERS,
        )

    bills, other_changes = compare(before, await asyncio.to_thread(take_snapshot, odoo))
    return Run(
        started_at=started_at,
        model=model_name,
        thinking=thinking,
        fresh=fresh,
        workers=workers,
        cases=[result for result, _ in first],
        second_submissions={result.case_id: result.decision for result, _ in second},
        bills=bills,
        other_changes=other_changes,
        tool_calls=[call for tools in (*used, sender) for call in tools.calls],
        replays=replays,
    )


async def _in_parallel[T, R](
    function: Callable[[T], Awaitable[R]], items: Iterable[T], workers: int
) -> list[R]:
    limit = asyncio.Semaphore(workers)

    async def run(item: T) -> R:
        async with limit:
            return await function(item)

    return list(await asyncio.gather(*map(run, items)))


def search_as_printed(
    case: Case, odoo: OdooClient, agent_db_url: str, provider: ModelProvider
) -> list[PolicySearch]:
    """The policy search of the workflow, for an invoice that was read without a mistake."""
    with psycopg.connect(agent_db_url) as conn:
        required = rules_as_printed(case, odoo, load_rules(conn))
        return find_evidence(
            conn,
            required,
            case.odoo.department,
            case.truth.invoice_date,
            rewrite_with(provider),
        ).searches


def rules_as_printed(
    case: Case, odoo: OdooClient, rules: Sequence[AnyRule]
) -> list[tuple[RuleType, AnyRule | None]]:
    invoice = read_invoice(case)
    order = get_purchase_order(odoo, case.truth.po_number or "")
    vendor = get_vendor_profile(odoo, case.truth.vendor_name)
    match = match_invoice(
        invoice.header(),
        mapped_lines(invoice, map_to_order(case, order)),
        invoice.surcharges(),
        order,
        list_goods_receipts(odoo, order.po_number),
        list_existing_bills(odoo, vendor.vendor_id).bills,
        rules,
    )
    return required_rules(match, order, invoice.invoice_date, rules)


def _to_result(
    case: Case,
    state: State,
    tools: RecordedTools,
    seconds: float,
    citations: list[Citation],
    crash: str | None,
) -> CaseResult:
    calls, evidence = state.get("calls", []), state.get("evidence")
    # A stored answer takes no time, so its original time is added.
    stored = sum(call.latency_ms for call in calls if call.status == "CACHED")
    holds = [w.arguments["risk_code"] for w in tools.writes if isinstance(w.result, HoldResult)]
    return CaseResult(
        case_id=case.case_id,
        decision=state.get("decision"),
        hitl_reason=state.get("hitl_reason"),
        required_role=state.get("required_role"),
        error=crash or state.get("error"),
        invoice=state.get("invoice"),
        order=state.get("order"),
        mappings=state.get("mappings", []),
        match=state.get("match"),
        searches=evidence.searches if evidence else [],
        citations=citations,
        hold=holds[0] if holds else None,
        calls=calls,
        latency_ms=round(seconds * 1000) + stored,
    )


def _find_citations(agent_db_url: str, thread_id: str, tools: RecordedTools) -> list[Citation]:
    """What a person gets to read: in the approval brief and on the bill."""
    with psycopg.connect(agent_db_url) as conn:
        briefs = conn.execute(
            "SELECT brief_json FROM approval_requests WHERE thread_id = %s", (thread_id,)
        ).fetchall()
    found = [Citation.model_validate(item) for (brief,) in briefs for item in brief["citations"]]
    for write in tools.writes:
        for text in write.arguments.get("citations", []):
            name, _, excerpt = text.partition(": ")
            doc_id, _, clause_id = name.partition(" ")
            found.append(Citation(doc_id=doc_id, clause_id=clause_id, excerpt=excerpt))
    return found


# --- Command line ---


@contextmanager
def answers_folder(stored: Path | None) -> Iterator[Path]:
    """Without stored answers an empty folder, so that the model is asked for every invoice.

    The new answers are kept for development, also if the run breaks off: each one used up a part
    of the free quota.
    """
    if stored:
        yield stored
        return
    with tempfile.TemporaryDirectory() as folder:
        try:
            yield Path(folder)
        finally:
            shutil.copytree(folder, STORED_ANSWERS, dirs_exist_ok=True)


def main() -> int:
    parser = argparse.ArgumentParser(description="Measure the release gates on the golden cases.")
    parser.add_argument(
        "--stored-answers",
        type=Path,
        nargs="?",
        const=STORED_ANSWERS,
        metavar="FOLDER",
        help="for development: use the model answers of an earlier run, by default those in "
        f"{STORED_ANSWERS.relative_to(ROOT)}, and add the missing ones",
    )
    parser.add_argument("--thinking", choices=get_args(Thinking), default=DEFAULT_THINKING)
    parser.add_argument(
        "--delay",
        type=float,
        default=FREE_TIER_DELAY,
        help="seconds between two calls to the model (default: %(default)s, for the free tier)",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=1,
        help="invoices at the same time; with more than 1, the latency is not reliable",
    )
    args = parser.parse_args()

    cases = Manifest.model_validate_json(MANIFEST.read_text(encoding="utf-8")).cases
    odoo = OdooClient.from_env()
    with ThreadPoolExecutor(WORKERS) as pool:
        checks = pool.map(lambda case: verify_case(odoo, case), cases)
        problems = [
            f"{case.case_id}: {problem}"
            for case, found in zip(cases, checks, strict=True)
            for problem in found
        ]
    if problems:
        print(*problems, "Odoo differs: run scripts/seed_fatura_to_odoo.py --reset", sep="\n")
        return 1

    logging.getLogger("httpx2").setLevel(logging.WARNING)  # else one line for every model call
    limit = RateLimit(args.delay)
    before = take_snapshot(odoo)
    with (
        answers_folder(args.stored_answers) as answers,
        temporary_agent_db(os.environ["AGENT_DB_URL"]) as agent_db_url,
    ):
        try:
            run = asyncio.run(
                evaluate(
                    cases,
                    odoo,
                    agent_db_url,
                    lambda case: Gemini(limit, answers, args.thinking),
                    model_name=DEFAULT_MODEL,
                    thinking=args.thinking,
                    fresh=not args.stored_answers,
                    workers=args.workers,
                )
            )
        except ExceptionGroup as errors:  # the MCP client puts every error into a group
            if errors.subgroup(NoAnswers) is None:
                raise
            print(f"stopped: {MAX_UNANSWERED} invoices in a row got no answer. Try again later.")
            return 1
        finally:
            remove_writes(odoo, agent_db_url)
    RUNS.mkdir(parents=True, exist_ok=True)
    stored = RUNS / f"run-{run.started_at:%Y%m%d-%H%M%S}.json"  # to build the report again
    stored.write_text(run.model_dump_json(indent=1), encoding="utf-8")

    report = build_report(cases, run, load_policies())
    for gate in report.gates:
        print("PASS" if gate.passed else "FAIL", f" {gate.name}: {gate} ({gate.target()})")
    print(f"report in {write_report(report)}, results in {stored}")

    bills, changes = compare(before, take_snapshot(odoo))
    left = [f"bill {bill.bill_id}" for bill in bills if bill.is_new] + changes
    if left:
        print("left in Odoo, please check:", *left, sep="\n  ")
    return 0 if report.passed and not left else 1


if __name__ == "__main__":
    sys.exit(main())
