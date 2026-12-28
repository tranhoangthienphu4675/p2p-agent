"""How the agent calls the MCP tools, with a server that answers from a list."""

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from mcp import Client
from mcp.server.mcpserver import MCPServer

from agent import odoo_tools
from agent.odoo_tools import OdooTools
from mcp_odoo_server.errors import ToolFailure
from mcp_odoo_server.schemas import HoldResult, PurchaseOrder, VendorProfile

HELD = HoldResult(erp_record_id=5, replayed=False)


def serve[T](
    answers: list[HoldResult | Exception], use: Callable[[OdooTools], Awaitable[T]]
) -> tuple[T, list[str]]:
    """The result, and the idempotency key of every write that reached the server."""
    server, keys, remaining = MCPServer("test"), [], iter(answers)

    def answer() -> HoldResult:
        result = next(remaining)
        if isinstance(result, Exception):
            raise result
        return result

    @server.tool()
    def place_payment_hold(
        idempotency_key: str,
        invoice_ref: str,
        risk_code: str,
        reason: str,
        evidence_summary: str,
        po_number: str | None = None,
    ) -> HoldResult:
        keys.append(idempotency_key)
        return answer()

    @server.tool()
    def get_vendor_profile(vendor_identifier: str) -> VendorProfile:
        answer()
        raise AssertionError

    @server.tool()
    def get_purchase_order(po_number: str) -> PurchaseOrder:
        answer()
        raise AssertionError

    async def main() -> T:
        async with Client(server) as client:
            return await use(OdooTools(client))

    return asyncio.run(main()), keys


def hold(tools: OdooTools) -> Awaitable[HoldResult]:
    return tools.place_hold(
        vendor_key=1,
        po_number=None,
        invoice_ref="INV-1",
        risk_code="PRICE_DISPUTE",
        reason="reason",
        evidence_summary="evidence",
    )


async def failure_of(call: Awaitable[Any]) -> ToolFailure:
    with pytest.raises(ToolFailure) as caught:
        await call
    return caught.value


@pytest.fixture(autouse=True)
def no_pauses(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(odoo_tools, "WRITE_RETRY_PAUSES", (0, 0))


def test_a_write_is_repeated_after_a_timeout_with_the_same_key() -> None:
    timeout = ToolFailure("ODOO_RPC_TIMEOUT", "no answer")
    result, keys = serve([timeout, timeout, HELD], hold)
    assert result == HELD
    assert len(keys) == 3 and len(set(keys)) == 1


def test_a_write_is_tried_three_times_at_most() -> None:
    timeouts: list[HoldResult | Exception] = [ToolFailure("ODOO_RPC_TIMEOUT", "no answer")] * 3
    failure, keys = serve(timeouts, lambda tools: failure_of(hold(tools)))
    assert failure.code == "ODOO_RPC_TIMEOUT"
    assert len(keys) == 3


def test_a_refused_write_is_not_repeated() -> None:
    # The message quotes an invoice that names another code; the first code counts.
    refused = ToolFailure("IDEMPOTENCY_CONFLICT", "invoice PO_NOT_FOUND: \n1")
    failure, keys = serve([refused], lambda tools: failure_of(hold(tools)))
    assert (failure.code, str(failure)) == ("IDEMPOTENCY_CONFLICT", str(refused))
    assert len(keys) == 1


def test_missing_records_are_none_but_other_failures_are_not() -> None:
    missing: list[HoldResult | Exception] = [ToolFailure("VENDOR_NOT_FOUND", "0 match")]
    assert serve(missing, lambda tools: tools.find_vendor("Nobody"))[0] is None
    missing = [ToolFailure("PO_NOT_FOUND", "0 match")]
    assert serve(missing, lambda tools: tools.find_order("PO-0"))[0] is None
    down: list[HoldResult | Exception] = [ToolFailure("ODOO_RPC_ERROR", "connection failed")]
    failure, _ = serve(down, lambda tools: failure_of(tools.find_order("PO-1")))
    assert failure.code == "ODOO_RPC_ERROR"


def test_a_bug_in_the_server_is_not_an_expected_failure() -> None:
    async def use(tools: OdooTools) -> None:
        with pytest.raises(RuntimeError, match="place_payment_hold"):
            await hold(tools)

    serve([ZeroDivisionError("bug")], use)
