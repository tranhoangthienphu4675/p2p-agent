"""Results of the MCP tools (docs/03-contracts-mcp.md, Section 2)."""

from typing import Literal

from shared.types import ContractModel, Money

Department = Literal["PROD", "IT", "FIN"]
RiskCode = Literal[
    "QTY_OVERBILLING",
    "PRICE_DISPUTE",
    "BANK_CHANGE_RISK",
    "PROMPT_INJECTION",
    "SPLIT_INVOICE",
    "LINE_MISMATCH",
]


class VendorProfile(ContractModel):
    vendor_id: int
    name: str
    vat: str | None
    active: bool
    verified_bank_accounts: list[str]


class PurchaseOrderLine(ContractModel):
    line_id: int
    sku: str | None
    name: str
    uom: str
    qty_ordered: Money
    qty_invoiced: Money  # on draft and posted bills, less credit notes
    unit_price: Money


class PurchaseOrder(ContractModel):
    po_id: int
    po_number: str
    vendor_id: int
    state: str
    department: Department | None
    is_urgent: bool
    currency: str
    lines: list[PurchaseOrderLine]


class ReceiptItem(ContractModel):
    sku: str | None
    uom: str
    qty_received: Money


class Receipt(ContractModel):
    grn_name: str
    state: str
    date_done: str
    items: list[ReceiptItem]


class GoodsReceipts(ContractModel):
    po_number: str
    receipts: list[Receipt]


class ExistingBill(ContractModel):
    bill_id: int
    invoice_ref: str | None
    po_number: str | None
    state: str
    amount_total: Money
    invoice_date: str | None


class ExistingBills(ContractModel):
    bills: list[ExistingBill]


class DraftBillResult(ContractModel):
    bill_id: int
    state: str
    amount_total: Money
    replayed: bool


class HoldResult(ContractModel):
    erp_record_id: int | None
    replayed: bool
