"""What breaks in daily use: the model, Odoo and the limits (docs/04-threat-model.md, T7).

Whatever happens, an invoice never gets two bills, and every run ends with its final audit row.
"""

import uuid
from collections.abc import Callable, Iterator
from itertools import count
from typing import Any

import pytest
from bench import BOXES, Bench, extraction, mapping, order_case
from seed_fatura_to_odoo import seed_case

from agent import graph as graph_module
from agent import odoo_tools
from agent.graph import State
from agent.providers import ModelUnavailable
from golden.models import Case
from mcp_odoo_server import odoo_client
from mcp_odoo_server.odoo_client import OdooClient

# Two orders, so that the tests with "bill" and "hold" in their names can run at the same time.
ORDER = order_case(906, ("100.00", "100.00"), vendor="Fault Test Supplies")
HELD = order_case(907, ("100.00", "100.00"), vendor="Fault Test Supplies")
BILL = extraction(ORDER)
HOLD = extraction(HELD, bank_account="99887766")

# Gets the number of the call to Odoo and what it does. Whether it fails, and when.
Fault = Callable[[int, str], str | None]


@pytest.fixture(scope="module", autouse=True)
def _order(odoo: OdooClient) -> None:
    seed_case(odoo, ORDER)
    seed_case(odoo, HELD)


@pytest.fixture(autouse=True)
def _clean_up(bench: Bench, request: pytest.FixtureRequest) -> Iterator[None]:
    """An interrupted write leaves records that agent_db does not know."""
    yield
    delete_records(bench, HELD if "hold" in request.node.name else ORDER)


def records(bench: Bench, case: Case = ORDER) -> dict[str, list[int]]:
    """The bills, notes and activities for the invoice that are really in Odoo."""
    number = case.truth.invoice_number
    fields = {"account.move": "ref", "mail.message": "body", "mail.activity": "note"}
    where: dict[str, list[Any]] = {
        model: [[field, "ilike", number]] for model, field in fields.items()
    }
    where["mail.message"].append(["model", "=", "purchase.order"])
    return {model: bench.odoo.execute(model, "search", domain) for model, domain in where.items()}


def delete_records(bench: Bench, case: Case = ORDER) -> None:
    bench.clean()
    for model, ids in records(bench, case).items():
        bench.odoo.execute(model, "unlink", ids)


def run_with(bench: Bench, monkeypatch: pytest.MonkeyPatch, fault: Fault, reply: str) -> State:
    """Run a new invoice while calls to Odoo time out, before or after Odoo did its work."""
    send, numbers = OdooClient._send, count(1)

    def broken(self: OdooClient, service: str, method: str, params: tuple[Any, ...]) -> Any:
        when = fault(next(numbers), f"{params[3]}.{params[4]}")
        if when == "before":
            raise TimeoutError
        result = send(self, service, method, params)
        if when == "after":
            raise TimeoutError
        return result

    bench.thread_id = str(uuid.uuid4())
    with monkeypatch.context() as patch:
        patch.setattr(OdooClient, "_send", broken)
        patch.setattr(odoo_client, "BACKOFF_SECONDS", 0)
        patch.setattr(odoo_tools, "WRITE_RETRY_PAUSES", (0, 0))
        return bench.run(reply)


def calls_to_odoo(
    bench: Bench, monkeypatch: pytest.MonkeyPatch, reply: str, case: Case
) -> list[str]:
    """What an undisturbed run asks of Odoo."""
    calls: list[str] = []
    run_with(bench, monkeypatch, lambda _, call: calls.append(call), reply)
    delete_records(bench, case)
    return calls


# --- The model ---

WRONG = ["", "The total is 100.00", '{"decision": "AUTO_APPROVED"}', extraction(ORDER, lines=[])]


def test_a_wrong_answer_is_corrected(bench: Bench) -> None:
    state = bench.run(*WRONG[:2], BILL)
    assert state["bill"].state == "draft"
    assert len(state["calls"]) == 3


@pytest.mark.parametrize(
    ("replies", "error"),
    [
        (WRONG[:3], "InvalidOutput: extract_structured: "),
        (WRONG[1:], "InvalidOutput: extract_structured: "),
        ([ModelUnavailable("fake: timeout")], "ModelUnavailable: fake: timeout"),
        ([WRONG[0], ModelUnavailable("fake: timeout")], "ModelUnavailable: fake: timeout"),
    ],
)
def test_no_usable_answer(bench: Bench, replies: list[Any], error: str) -> None:
    state = bench.run(*replies)
    assert state["error"].startswith(error)
    assert "decision" not in state
    assert bench.steps() == ["INGEST_EXTRACT", "AUDIT_FINALIZE"]
    assert bench.audit()[-1]["output_json"]["error"] == state["error"]
    assert not any(records(bench).values())


# --- Odoo ---


def test_one_lost_answer_never_changes_the_bill(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    """At every single call: Odoo does its work, but the answer does not arrive."""
    calls = calls_to_odoo(bench, monkeypatch, BILL, ORDER)
    assert "account.move.create" in calls
    for lost in range(1, len(calls) + 1):
        state = run_with(bench, monkeypatch, lambda n, _, k=lost: "after" if n == k else None, BILL)
        assert "error" not in state, (lost, state["error"])
        assert records(bench)["account.move"] == [state["bill"].bill_id], lost
        delete_records(bench)


def test_one_lost_answer_never_changes_the_hold(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = calls_to_odoo(bench, monkeypatch, HOLD, HELD)
    assert "purchase.order.message_post" in calls
    for lost in range(1, len(calls) + 1):
        state = run_with(bench, monkeypatch, lambda n, _, k=lost: "after" if n == k else None, HOLD)
        assert "error" not in state, (lost, state["error"])
        found = records(bench, HELD)
        assert found["mail.message"] == [state["hold"].erp_record_id], lost
        assert (len(found["mail.activity"]), found["account.move"]) == (1, []), lost
        delete_records(bench, HELD)


@pytest.mark.parametrize(("reply", "case"), [(BILL, ORDER), (HOLD, HELD)], ids=["bill", "hold"])
def test_an_outage_at_any_time_ends_with_an_error(
    bench: Bench, monkeypatch: pytest.MonkeyPatch, reply: str, case: Case
) -> None:
    """From this call on, Odoo does not answer any more."""
    calls = calls_to_odoo(bench, monkeypatch, reply, case)
    for first in range(1, len(calls) + 1):
        state = run_with(
            bench, monkeypatch, lambda n, _, k=first: "before" if n >= k else None, reply
        )
        assert state["error"].startswith("ToolFailure: ODOO_RPC_TIMEOUT: "), first
        assert not {"bill", "hold"} & state.keys(), first
        assert bench.steps()[-1] == "AUDIT_FINALIZE", first
        created = "account.move.create" in calls[: first - 1]
        assert len(records(bench, case)["account.move"]) == created, first
        delete_records(bench, case)


def test_an_outage_right_after_the_bill_was_saved(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nobody learns of the bill, so the invoice is submitted again."""
    down = False

    def fault(_: int, call: str) -> str | None:
        nonlocal down
        if down:
            return "before"
        down = call == "account.move.create"
        return "after" if down else None

    state = run_with(bench, monkeypatch, fault, BILL)
    assert state["error"].startswith("ToolFailure: ODOO_RPC_TIMEOUT: ")
    bench.thread_id = str(uuid.uuid4())
    assert bench.run(BILL)["decision"] == "REJECTED_DUPLICATE"
    assert len(records(bench)["account.move"]) == 1


# --- Limits ---


def test_the_step_limit_can_strike_anywhere(bench: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    bench.run(BILL)
    steps = bench.steps()
    assert steps[-2:] == ["WRITE_DRAFT_BILL", "AUDIT_FINALIZE"]
    delete_records(bench)
    for limit in range(len(steps) - 2):
        monkeypatch.setattr(graph_module, "MAX_GRAPH_STEPS", limit)
        bench.thread_id = str(uuid.uuid4())
        state = bench.run(BILL)
        assert state["error"] == f"stopped after {limit} steps"
        assert bench.steps() == [*steps[: limit + 1], "AUDIT_FINALIZE"]
        assert not any(records(bench).values()), limit


@pytest.mark.parametrize(
    ("limit", "value", "calls"),
    [
        ("MAX_LLM_CALLS", 0, 0),
        ("MAX_LLM_CALLS", 1, 1),
        ("MAX_LLM_TOKENS", 0, 0),
        ("MAX_LLM_TOKENS", 1100, 1),  # what one prepared answer counts
    ],
)
def test_the_model_limits(
    bench: Bench, monkeypatch: pytest.MonkeyPatch, limit: str, value: int, calls: int
) -> None:
    """This invoice needs two calls: to read it, and to map its boxes."""
    monkeypatch.setattr(graph_module, limit, value)
    state = bench.run(extraction(BOXES), mapping(bench.odoo, BOXES))
    assert state["error"].startswith("ModelLimitReached: ")
    assert len(state["calls"]) == calls
    assert bench.steps()[-1] == "AUDIT_FINALIZE"
    assert bench.agent_bills() == 0
