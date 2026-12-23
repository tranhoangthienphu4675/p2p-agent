"""The four read-only tools."""

import re
from typing import Any

from mcp_odoo_server.errors import ToolFailure
from mcp_odoo_server.odoo_client import OdooClient, to_decimal
from mcp_odoo_server.schemas import (
    ExistingBill,
    ExistingBills,
    GoodsReceipts,
    PurchaseOrder,
    PurchaseOrderLine,
    Receipt,
    ReceiptItem,
    VendorProfile,
)

_ORDER_TAG = re.compile(r"\bdepartment=(PROD|IT|FIN); is_urgent=(true|false)\b")


def get_vendor_profile(odoo: OdooClient, vendor_identifier: str) -> VendorProfile:
    # The text comes from an invoice: its % and _ must not act as wildcards.
    pattern = re.sub(r"([\\%_])", r"\\\1", " ".join(vendor_identifier.split()))
    rows = odoo.search_read(
        "res.partner",
        [
            ["supplier_rank", ">", 0],
            ["parent_id", "=", False],
            "|",
            ["name", "=ilike", pattern],
            ["vat", "=ilike", pattern],
        ],
        ["name", "vat", "active"],
        context={"active_test": False},
    )
    if not pattern or len(rows) != 1:
        found = len(rows) if pattern else 0
        raise ToolFailure("VENDOR_NOT_FOUND", f"{found} vendors match {vendor_identifier!r}")
    (vendor,) = rows
    accounts = odoo.search_read(
        "res.partner.bank", [["partner_id", "=", vendor["id"]]], ["acc_number"], order="id"
    )
    return VendorProfile(
        vendor_id=vendor["id"],
        name=vendor["name"],
        vat=vendor["vat"] or None,
        active=vendor["active"],
        verified_bank_accounts=[account["acc_number"] for account in accounts],
    )


def find_order(odoo: OdooClient, po_number: str, fields: list[str]) -> dict[str, Any]:
    orders = odoo.search_read("purchase.order", [["name", "=", po_number]], fields)
    if len(orders) != 1:
        raise ToolFailure("PO_NOT_FOUND", f"{len(orders)} purchase orders match {po_number!r}")
    return orders[0]


def get_purchase_order(odoo: OdooClient, po_number: str) -> PurchaseOrder:
    order = find_order(odoo, po_number, ["name", "partner_id", "state", "currency_id", "notes"])
    lines = odoo.search_read(
        "purchase.order.line",
        [["order_id", "=", order["id"]], ["display_type", "=", False]],
        ["name", "product_id", "product_uom", "product_qty", "qty_invoiced", "price_unit"],
        order="sequence, id",
    )
    skus = _skus(odoo, lines)
    tag = _ORDER_TAG.search(order["notes"] or "")
    return PurchaseOrder.model_validate(
        {
            "po_id": order["id"],
            "po_number": order["name"],
            "vendor_id": order["partner_id"][0],
            "state": order["state"],
            "department": tag[1] if tag else None,
            "is_urgent": tag is not None and tag[2] == "true",
            "currency": order["currency_id"][1],
            "lines": [
                PurchaseOrderLine(
                    line_id=line["id"],
                    sku=skus.get(line["id"]),
                    name=line["name"],
                    uom=line["product_uom"][1],
                    qty_ordered=to_decimal(line["product_qty"]),
                    qty_invoiced=to_decimal(line["qty_invoiced"]),
                    unit_price=to_decimal(line["price_unit"]),
                )
                for line in lines
            ],
        }
    )


def list_goods_receipts(odoo: OdooClient, po_number: str) -> GoodsReceipts:
    order = find_order(odoo, po_number, ["name"])
    pickings = odoo.search_read(
        "stock.picking",
        [
            ["purchase_id", "=", order["id"]],
            ["picking_type_code", "=", "incoming"],
            ["state", "=", "done"],
        ],
        ["name", "state", "date_done"],
        order="date_done, id",
    )
    moves = odoo.search_read(
        "stock.move",
        [["picking_id", "in", [picking["id"] for picking in pickings]], ["state", "=", "done"]],
        ["picking_id", "product_id", "product_uom", "quantity"],
        order="id",
    )
    skus = _skus(odoo, moves)
    receipts = [
        Receipt(
            grn_name=picking["name"],
            state=picking["state"],
            date_done=picking["date_done"],
            items=[
                ReceiptItem(
                    sku=skus.get(move["id"]),
                    uom=move["product_uom"][1],
                    qty_received=to_decimal(move["quantity"]),
                )
                for move in moves
                if move["picking_id"][0] == picking["id"]
            ],
        )
        for picking in pickings
    ]
    return GoodsReceipts(po_number=order["name"], receipts=receipts)


def list_existing_bills(
    odoo: OdooClient, vendor_id: int, po_number: str | None = None
) -> ExistingBills:
    domain: list[Any] = [["partner_id", "=", vendor_id], ["move_type", "=", "in_invoice"]]
    if po_number is not None:
        # A bill entered by hand may be linked to the order without naming it as its origin.
        domain += [
            "|",
            ["invoice_origin", "=", po_number],
            ["invoice_line_ids.purchase_line_id.order_id.name", "=", po_number],
        ]
    rows = odoo.search_read(
        "account.move",
        domain,
        ["ref", "invoice_origin", "state", "amount_total", "invoice_date"],
        order="id",
    )
    bills = [
        ExistingBill(
            bill_id=row["id"],
            invoice_ref=row["ref"] or None,
            po_number=row["invoice_origin"] or None,
            state=row["state"],
            amount_total=to_decimal(row["amount_total"]),
            invoice_date=row["invoice_date"] or None,
        )
        for row in rows
    ]
    return ExistingBills(bills=bills)


def _skus(odoo: OdooClient, rows: list[dict[str, Any]]) -> dict[int, str]:
    """The product SKU of each row that has one, by row id."""
    product_of = {row["id"]: row["product_id"][0] for row in rows if row["product_id"]}
    products = odoo.search_read(
        "product.product",
        [["id", "in", sorted(set(product_of.values()))]],
        ["default_code"],
        context={"active_test": False},
    )
    codes = {product["id"]: product["default_code"] for product in products}
    return {row: codes[product] for row, product in product_of.items() if codes.get(product)}
