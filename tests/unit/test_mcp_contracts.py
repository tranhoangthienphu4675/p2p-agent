import asyncio
import http.client
import xmlrpc.client
from datetime import date
from typing import Any, cast

import pytest
from mcp import Client
from pydantic import ValidationError

from mcp_odoo_server import odoo_client
from mcp_odoo_server.errors import ToolFailure
from mcp_odoo_server.odoo_client import OdooClient
from mcp_odoo_server.server import build_server
from mcp_odoo_server.writes import _to_html
from shared.hashing import bill_payload_hash, idempotency_key, normalize_invoice_ref
from shared.types import BillLine

LINE = {"line_id": 7, "description": "Pen", "qty": "2", "unit_price": "1.5"}


def call(name: str, arguments: dict[str, Any]) -> str:
    """Call a tool of a server without Odoo and return the error text."""

    async def run() -> str:
        async with Client(build_server(cast(OdooClient, None), "")) as client:
            result = await client.call_tool(name, arguments)
        assert result.is_error
        return str(result.content)

    return asyncio.run(run())


def test_server_has_exactly_the_six_contract_tools() -> None:
    async def run() -> dict[str, tuple[set[str], set[str]]]:
        async with Client(build_server(cast(OdooClient, None), "")) as client:
            tools = (await client.list_tools()).tools
        return {
            tool.name: (
                set(tool.input_schema["properties"]),
                set(tool.input_schema.get("required", [])),
            )
            for tool in tools
        }

    bill = {
        "idempotency_key", "thread_id", "approval_id", "po_number", "vendor_id", "invoice_ref",
        "invoice_date", "lines", "decision_summary", "citations",
    }  # fmt: skip
    hold = {"idempotency_key", "invoice_ref", "risk_code", "reason", "evidence_summary"}
    assert asyncio.run(run()) == {
        "get_vendor_profile": ({"vendor_identifier"}, {"vendor_identifier"}),
        "get_purchase_order": ({"po_number"}, {"po_number"}),
        "list_goods_receipts": ({"po_number"}, {"po_number"}),
        "list_existing_bills": ({"vendor_id", "po_number"}, {"vendor_id"}),
        "create_draft_vendor_bill": (bill, bill),
        "place_payment_hold": (hold | {"po_number"}, hold),
    }


@pytest.mark.parametrize(
    ("invoice_ref", "expected"),
    [("inv/44-70 651", "INV4470651"), (" INV4470651 ", "INV4470651"), ("ＩＮＶ１", "INV1")],
)
def test_normalize_invoice_ref(invoice_ref: str, expected: str) -> None:
    assert normalize_invoice_ref(invoice_ref) == expected


def test_normalize_rejects_a_reference_without_letters_or_digits() -> None:
    with pytest.raises(ValueError, match="no letters or digits"):
        normalize_invoice_ref("--/")


def test_idempotency_key_follows_the_formula() -> None:
    key = idempotency_key(12, "inv-1", "create_draft_vendor_bill")
    # printf '12:INV1:create_draft_vendor_bill' | sha256sum
    assert key == "1e1ae2320f3199bbc1ed707a6c71c74e1d3cbbe5fb034857d2cc7a36dd52fdf0"
    assert key == idempotency_key(12, "INV 1", "create_draft_vendor_bill")
    assert key != idempotency_key(12, "inv-1", "place_payment_hold")
    assert key != idempotency_key(13, "inv-1", "create_draft_vendor_bill")


def bill_hash(**changes: Any) -> str:
    line = BillLine.model_validate(LINE | changes.pop("line", {}))
    payload = {
        "vendor_id": 1,
        "po_number": "PO-1",
        "invoice_ref": "INV-1",
        "invoice_date": date(2026, 1, 2),
    }
    return bill_payload_hash(**(payload | changes), lines=[line])


def test_payload_hash_ignores_formatting_but_not_values() -> None:
    assert bill_hash() == bill_hash(line={"qty": "2.00", "unit_price": "1.50"})
    changed = [
        bill_hash(vendor_id=2),
        bill_hash(po_number="PO-2"),
        bill_hash(invoice_ref="INV-2"),
        bill_hash(invoice_date=date(2026, 1, 3)),
        bill_hash(line={"line_id": 8}),
        bill_hash(line={"qty": "3"}),
        bill_hash(line={"unit_price": "1.51"}),
        bill_hash(line={"description": "Pencil"}),
    ]
    assert len({bill_hash(), *changed}) == 1 + len(changed)


@pytest.mark.parametrize(
    "change",
    [{"qty": 2}, {"qty": 2.0}, {"qty": "0"}, {"qty": "-1"}, {"qty": "1.005"}, {"unit_price": "$5"},
     {"unit_price": "-0.01"}, {"unit_price": "1,000.00"}, {"unit_price": "NaN"}],
)  # fmt: skip
def test_bad_amounts_have_the_standard_code(change: dict[str, Any]) -> None:
    with pytest.raises(ValidationError, match="INVALID_AMOUNT_FORMAT"):
        BillLine.model_validate(LINE | change)


def test_bad_amount_code_reaches_the_client() -> None:
    arguments = {
        "idempotency_key": "0" * 64,
        "thread_id": "t",
        "approval_id": None,
        "po_number": "PO-1",
        "vendor_id": 1,
        "invoice_ref": "INV-1",
        "invoice_date": "2026-01-02",
        "lines": [LINE | {"unit_price": 1.5}],
        "decision_summary": "s",
        "citations": [],
    }
    assert "INVALID_AMOUNT_FORMAT: " in call("create_draft_vendor_bill", arguments)
    # A key that was not computed from the invoice never reaches Odoo or the database.
    assert "IDEMPOTENCY_CONFLICT: " in call(
        "create_draft_vendor_bill", arguments | {"lines": [LINE]}
    )


def test_unknown_risk_code_is_rejected() -> None:
    arguments = {
        "idempotency_key": "0" * 64,
        "invoice_ref": "INV-1",
        "risk_code": "OTHER",
        "reason": "r",
        "evidence_summary": "e",
    }
    assert "risk_code" in call("place_payment_hold", arguments)


def test_untrusted_text_is_escaped() -> None:
    assert _to_html(["<img src=x>", "a & b"]) == "<p>&lt;img src=x&gt;</p><p>a &amp; b</p>"


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """An OdooClient that logs in, then fails every call with the error in `client_error`."""
    made: list[str] = []
    monkeypatch.setattr(odoo_client.time, "sleep", lambda seconds: made.append(f"sleep {seconds}"))
    return made


def failing_client(monkeypatch: pytest.MonkeyPatch, calls: list[str], error: Exception) -> Any:
    def send(self: OdooClient, service: str, method: str, params: tuple[Any, ...]) -> Any:
        if method == "authenticate":
            return 2
        calls.append(params[4])
        raise error

    monkeypatch.setattr(OdooClient, "_send", send)
    return OdooClient("http://odoo", "db", "u", "p")


@pytest.mark.parametrize(
    ("error", "code"),
    [
        (TimeoutError(), "ODOO_RPC_TIMEOUT"),
        (ConnectionRefusedError(), "ODOO_RPC_ERROR"),
        (http.client.RemoteDisconnected(), "ODOO_RPC_ERROR"),
        (xmlrpc.client.ProtocolError("http://odoo", 502, "Bad Gateway", {}), "ODOO_RPC_ERROR"),
    ],
)
def test_reads_are_retried_with_backoff_and_writes_are_not(
    monkeypatch: pytest.MonkeyPatch, calls: list[str], error: Exception, code: str
) -> None:
    client = failing_client(monkeypatch, calls, error)
    with pytest.raises(ToolFailure, match=code):
        client.search_read("res.partner", [], [])
    assert calls == ["search_read", "sleep 0.5", "search_read", "sleep 1.0", "search_read"]

    calls.clear()
    with pytest.raises(ToolFailure, match=code):
        client.execute("account.move", "create", {})
    assert calls == ["create"]


def test_odoo_faults_are_not_retried(monkeypatch: pytest.MonkeyPatch, calls: list[str]) -> None:
    fault = xmlrpc.client.Fault(1, "Traceback ...\n  secret line\nValueError: bad field\n")
    client = failing_client(monkeypatch, calls, fault)
    with pytest.raises(ToolFailure) as caught:
        client.search_read("res.partner", [], [])
    assert str(caught.value) == "ODOO_RPC_ERROR: ValueError: bad field"
    assert calls == ["search_read"]
