"""The tools of the MCP server as typed functions. The agent has no other way to reach Odoo."""

import asyncio
import re
from collections.abc import Sequence
from datetime import date
from typing import Any, get_args

from mcp import Client
from mcp_types import TextContent

from mcp_odoo_server.errors import ErrorCode, ToolFailure
from mcp_odoo_server.schemas import (
    DraftBillResult,
    ExistingBill,
    ExistingBills,
    GoodsReceipts,
    HoldResult,
    PurchaseOrder,
    RiskCode,
    VendorProfile,
)
from shared.hashing import idempotency_key
from shared.types import BillLine, ContractModel

WRITE_RETRY_PAUSES = (1, 3)  # seconds
_FAILURE = re.compile(rf"\b({'|'.join(get_args(ErrorCode))}): (.*)", re.DOTALL)


class OdooTools:
    """Needs a connected client. An expected failure raises ToolFailure with its code."""

    def __init__(self, client: Client) -> None:
        self._client = client

    async def find_vendor(self, name: str) -> VendorProfile | None:
        try:
            return await self._call("get_vendor_profile", VendorProfile, vendor_identifier=name)
        except ToolFailure as failure:
            if failure.code != "VENDOR_NOT_FOUND":
                raise
            return None

    async def find_order(self, po_number: str | None) -> PurchaseOrder | None:
        if po_number is None:
            return None
        try:
            return await self._call("get_purchase_order", PurchaseOrder, po_number=po_number)
        except ToolFailure as failure:
            if failure.code != "PO_NOT_FOUND":
                raise
            return None

    async def list_receipts(self, po_number: str) -> GoodsReceipts:
        return await self._call("list_goods_receipts", GoodsReceipts, po_number=po_number)

    async def list_bills(self, vendor_id: int) -> list[ExistingBill]:
        """All bills of the vendor, on any order."""
        return (await self._call("list_existing_bills", ExistingBills, vendor_id=vendor_id)).bills

    async def create_draft_bill(
        self,
        *,
        thread_id: str,
        approval_id: str | None,
        po_number: str,
        vendor_id: int,
        invoice_ref: str,
        invoice_date: date,
        lines: Sequence[BillLine],
        decision_summary: str,
        citations: Sequence[str],
    ) -> DraftBillResult:
        return await self._write(
            "create_draft_vendor_bill",
            DraftBillResult,
            idempotency_key=idempotency_key(vendor_id, invoice_ref, "create_draft_vendor_bill"),
            thread_id=thread_id,
            approval_id=approval_id,
            po_number=po_number,
            vendor_id=vendor_id,
            invoice_ref=invoice_ref,
            invoice_date=invoice_date.isoformat(),
            lines=[line.model_dump(mode="json") for line in lines],
            decision_summary=decision_summary,
            citations=list(citations),
        )

    async def place_hold(
        self,
        *,
        vendor_key: int | str,
        po_number: str | None,
        invoice_ref: str,
        risk_code: RiskCode,
        reason: str,
        evidence_summary: str,
    ) -> HoldResult:
        return await self._write(
            "place_payment_hold",
            HoldResult,
            idempotency_key=idempotency_key(vendor_key, invoice_ref, "place_payment_hold"),
            po_number=po_number,
            invoice_ref=invoice_ref,
            risk_code=risk_code,
            reason=reason,
            evidence_summary=evidence_summary,
        )

    async def _write[T: ContractModel](self, tool: str, output: type[T], **arguments: Any) -> T:
        """Repeat after a timeout. The idempotency key prevents a second record in Odoo."""
        for pause in WRITE_RETRY_PAUSES:
            try:
                return await self._call(tool, output, **arguments)
            except ToolFailure as failure:
                if failure.code != "ODOO_RPC_TIMEOUT":
                    raise
            await asyncio.sleep(pause)
        return await self._call(tool, output, **arguments)

    async def _call[T: ContractModel](self, tool: str, output: type[T], **arguments: Any) -> T:
        result = await self._client.call_tool(tool, arguments)
        if not result.is_error:
            return output.model_validate(result.structured_content)
        text = "\n".join(part.text for part in result.content if isinstance(part, TextContent))
        failure = _FAILURE.search(text)
        if failure is None:
            raise RuntimeError(text)  # a wrong argument or a bug, not a failure of Odoo
        code = next(code for code in get_args(ErrorCode) if code == failure[1])
        raise ToolFailure(code, failure[2])
