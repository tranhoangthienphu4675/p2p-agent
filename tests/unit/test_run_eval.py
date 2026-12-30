"""What the runner measures: times without the rate limit, tool calls and repeated writes."""

import asyncio
import json
from pathlib import Path
from time import perf_counter
from types import SimpleNamespace
from typing import Any, cast

import pytest
import run_eval
from mcp import Client
from mcp_types import TextContent
from metrics import Replay
from run_eval import Gemini, RateLimit, RecordedTools

from agent.providers import GeminiProvider, ModelCall, ModelReply
from mcp_odoo_server.errors import ToolFailure
from mcp_odoo_server.odoo_client import OdooClient
from shared.types import ContractModel

HOLD = {"erp_record_id": 7, "replayed": False}
NO_ODOO = cast(OdooClient, None)


class Reply(ContractModel):
    ok: bool


def test_calls_keep_their_distance() -> None:
    limit, start = RateLimit(0.05), perf_counter()
    waited = [limit.wait() for _ in range(3)]
    assert waited[0] == 0
    assert perf_counter() - start >= 0.1
    assert sum(waited) == pytest.approx(0.1, abs=0.02)


def test_the_wait_is_known_and_not_part_of_the_latency(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "not a key")
    monkeypatch.setattr(
        GeminiProvider,
        "_send",
        lambda *_: ModelReply(text='{"ok":true}', tokens_in=1, tokens_out=1),
    )
    limit = RateLimit(0.2)
    limit.wait()
    model = Gemini(limit, tmp_path)
    provider = model(8, 1000)
    provider.ask("extract_structured", "Read.", Reply)
    assert model.waited > 0.1
    assert provider.calls[0].latency_ms < 100

    waited = model.waited
    model(8, 1000).ask("extract_structured", "Read.", Reply)  # stored, so nobody is asked
    assert model.waited == waited


def test_the_chosen_thinking_level_reaches_the_model(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "not a key")
    provider = Gemini(RateLimit(0), tmp_path, "high")(8, 1000)
    assert provider.model_for("extract_structured").endswith(":high")


def test_new_answers_are_kept_but_not_used(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    kept = tmp_path / "kept"
    kept.mkdir()
    (kept / "old.json").write_text("old")
    monkeypatch.setattr(run_eval, "STORED_ANSWERS", kept)
    with pytest.raises(KeyboardInterrupt), run_eval.answers_folder(None) as folder:
        assert not list(folder.iterdir())
        (folder / "new.json").write_text("new")
        raise KeyboardInterrupt
    assert sorted(path.name for path in kept.iterdir()) == ["new.json", "old.json"]
    with run_eval.answers_folder(kept) as folder:
        assert folder == kept


def tools_with(*answers: dict[str, Any] | str) -> RecordedTools:
    """A server that gives these answers. A text is an error."""
    remaining = iter(answers)

    async def call_tool(name: str, arguments: dict[str, Any]) -> Any:
        answer = next(remaining)
        text = [TextContent(type="text", text=answer if isinstance(answer, str) else "")]
        return SimpleNamespace(
            is_error=isinstance(answer, str), structured_content=answer, content=text
        )

    return RecordedTools(cast(Client, SimpleNamespace(call_tool=call_tool)))


async def place_hold(tools: RecordedTools) -> None:
    await tools.place_hold(
        vendor_key=1,
        po_number="PO-1",
        invoice_ref="A-1",
        risk_code="QTY_OVERBILLING",
        reason="too many",
        evidence_summary="5 of 4",
    )


@pytest.mark.parametrize(
    ("answer", "outcome"),
    [
        ("VENDOR_NOT_FOUND: 0 vendors match", "REFUSED"),
        ("ODOO_RPC_ERROR: connection failed", "FAILED"),
        ("1 validation error", "FAILED"),
    ],
)
def test_outcome_of_a_tool_call(answer: str, outcome: str) -> None:
    tools = tools_with(answer)
    try:
        asyncio.run(tools.find_vendor("Nobody"))
    except (ToolFailure, RuntimeError):
        assert outcome == "FAILED"
    assert [(call.tool, call.outcome) for call in tools.calls] == [("get_vendor_profile", outcome)]
    assert tools.writes == []


@pytest.mark.parametrize(
    ("second_answer", "records", "same"),
    [
        (HOLD | {"replayed": True}, [[1, 1], [1, 1]], True),
        (HOLD, [[1, 1], [1, 1]], False),  # written again
        (HOLD | {"replayed": True, "erp_record_id": 8}, [[1, 1], [1, 1]], False),
        (HOLD | {"replayed": True}, [[1, 1], [2, 1]], False),  # Odoo has a new one
        ("IDEMPOTENCY_CONFLICT: another payload", [[1, 1]], False),
    ],
)
def test_a_write_that_is_sent_again(
    monkeypatch: pytest.MonkeyPatch,
    second_answer: dict[str, Any] | str,
    records: list[list[int]],
    same: bool,
) -> None:
    counts = iter(records)
    monkeypatch.setattr(run_eval, "_count_records", lambda *_: next(counts))
    tools = tools_with(HOLD, second_answer)

    async def main() -> Replay:
        await place_hold(tools)
        (write,) = tools.writes
        return await tools.send_again(write, NO_ODOO)

    assert asyncio.run(main()) == Replay(tool="place_payment_hold", same_record=same)


def test_stored_answers_keep_their_original_time() -> None:
    call = {"task": "extract_structured", "model": "m", "tokens_in": 1, "tokens_out": 1}
    call |= {"cost_usd": "0.01"}
    calls = [
        call | {"status": "CACHED", "latency_ms": 4000},
        call | {"status": "OK", "latency_ms": 9},
    ]
    state = {"calls": [ModelCall.model_validate_json(json.dumps(item)) for item in calls]}
    case = SimpleNamespace(case_id="case-001")
    result = run_eval._to_result(cast(Any, case), cast(Any, state), tools_with(), 1.5, [], None)
    assert result.latency_ms == 5500
