"""The MCP server: the only way for the agent to reach Odoo, with exactly 6 tools.

Run with: uv run --env-file .env python -m mcp_odoo_server.server
"""

import os
from datetime import date
from typing import Annotated

from mcp.server.mcpserver import MCPServer
from mcp_types import ToolAnnotations
from pydantic import AfterValidator, Field

from mcp_odoo_server import reads, writes
from mcp_odoo_server.odoo_client import OdooClient
from mcp_odoo_server.schemas import (
    DraftBillResult,
    ExistingBills,
    GoodsReceipts,
    HoldResult,
    PurchaseOrder,
    RiskCode,
    VendorProfile,
)
from shared.hashing import normalize_invoice_ref
from shared.types import BillLine


def _check_ref(invoice_ref: str) -> str:
    normalize_invoice_ref(invoice_ref)
    return invoice_ref


Key = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
InvoiceRef = Annotated[str, AfterValidator(_check_ref)]
Text = Annotated[str, Field(min_length=1)]


def build_server(odoo: OdooClient, agent_db_url: str) -> MCPServer:
    server = MCPServer("p2p-odoo")
    read_only = ToolAnnotations(read_only_hint=True)
    write = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=True)

    @server.tool(annotations=read_only)
    def get_vendor_profile(vendor_identifier: str) -> VendorProfile:
        """Find a vendor by its full name or VAT number, with its verified bank accounts."""
        return reads.get_vendor_profile(odoo, vendor_identifier)

    @server.tool(annotations=read_only)
    def get_purchase_order(po_number: str) -> PurchaseOrder:
        """Get a purchase order with its department, urgency and lines."""
        return reads.get_purchase_order(odoo, po_number)

    @server.tool(annotations=read_only)
    def list_goods_receipts(po_number: str) -> GoodsReceipts:
        """List the completed goods receipts of a purchase order."""
        return reads.list_goods_receipts(odoo, po_number)

    @server.tool(annotations=read_only)
    def list_existing_bills(vendor_id: int, po_number: str | None = None) -> ExistingBills:
        """List the bills of a vendor. Omit po_number to check for duplicates on any order."""
        return reads.list_existing_bills(odoo, vendor_id, po_number)

    @server.tool(annotations=write)
    def create_draft_vendor_bill(
        idempotency_key: Key,
        thread_id: Text,
        approval_id: str | None,
        po_number: Text,
        vendor_id: int,
        invoice_ref: InvoiceRef,
        invoice_date: date,
        lines: list[BillLine],
        decision_summary: Text,
        citations: list[str],
    ) -> DraftBillResult:
        """Create a draft vendor bill. Needs a recorded approval of exactly this bill."""
        return writes.create_draft_vendor_bill(
            odoo,
            agent_db_url,
            key=idempotency_key,
            thread_id=thread_id,
            approval_id=approval_id,
            po_number=po_number,
            vendor_id=vendor_id,
            invoice_ref=invoice_ref,
            invoice_date=invoice_date,
            lines=lines,
            decision_summary=decision_summary,
            citations=citations,
        )

    @server.tool(annotations=write)
    def place_payment_hold(
        idempotency_key: Key,
        invoice_ref: InvoiceRef,
        risk_code: RiskCode,
        reason: Text,
        evidence_summary: Text,
        po_number: str | None = None,
    ) -> HoldResult:
        """Record a payment hold and, if a purchase order is given, flag it in Odoo."""
        return writes.place_payment_hold(
            odoo,
            agent_db_url,
            key=idempotency_key,
            invoice_ref=invoice_ref,
            risk_code=risk_code,
            reason=reason,
            evidence_summary=evidence_summary,
            po_number=po_number,
        )

    return server


def main() -> None:
    build_server(OdooClient.from_env(), os.environ["AGENT_DB_URL"]).run()


if __name__ == "__main__":
    main()
