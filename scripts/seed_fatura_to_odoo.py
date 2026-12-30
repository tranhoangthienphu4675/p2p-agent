"""Create the Odoo records of the golden cases: vendor, products, order, receipts, earlier bills.

Safe to run again: existing records are kept, missing ones are added, and every case is read back
and compared with data/golden/manifest.json.

Run with: uv run --env-file .env python scripts/seed_fatura_to_odoo.py [--reset]
"""

import argparse
import sys
from collections.abc import Iterator
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from golden.models import SPLIT_WINDOW, Case, Manifest
from mcp_odoo_server.odoo_client import OdooClient, to_decimal
from shared.types import format_money

MANIFEST = Path(__file__).parents[1] / "data/golden/manifest.json"
NO_TAX: list[Any] = [
    (6, 0, [])
]  # Odoo would add its default purchase tax; golden invoices have none.


def main() -> int:
    parser = argparse.ArgumentParser(description="Seed the golden cases into Odoo.")
    parser.add_argument(
        "--reset",
        action="store_true",
        help="first delete all draft bills of the golden vendors, such as those of an earlier run",
    )
    args = parser.parse_args()

    cases = Manifest.model_validate_json(MANIFEST.read_text(encoding="utf-8")).cases
    odoo = OdooClient.from_env()
    if args.reset:
        print(f"deleted {delete_draft_bills(odoo, cases)} draft bills")
    failed = False
    for case in cases:
        created = seed_case(odoo, case)
        problems = verify_case(odoo, case)
        failed = failed or bool(problems)
        status = "MISMATCH" if problems else "ok"
        print(f"{case.case_id} {case.truth.po_number}: {status}, created {created} records")
        for problem in problems:
            print(f"    {problem}")
    if failed:
        print(
            "Odoo differs from the manifest. Extra draft bills: use --reset. Confirmed orders and "
            "receipts cannot be deleted in Odoo: recreate its database (see docs/DEVELOPMENT.md)."
        )
    return 1 if failed else 0


def seed_case(odoo: OdooClient, case: Case) -> int:
    """Add what is missing and return the number of new records."""
    vendor_id, created = _ensure_vendor(odoo, case)
    product_ids = []
    for code, line in zip(product_codes(case), case.truth.lines, strict=True):
        values = {
            "name": line.description,
            "default_code": code,
            "type": "consu",
            "supplier_taxes_id": NO_TAX,
        }
        product_id, new = _ensure(odoo, "product.product", [["default_code", "=", code]], values)
        product_ids.append(product_id)
        created += new

    order_id, new = _ensure_order(odoo, case, vendor_id, product_ids)
    created += new + _add_receipts(odoo, case, order_id, product_ids)
    if case.odoo.already_billed:
        created += _ensure_same_bill(odoo, case, vendor_id, order_id)
    for bill in case.odoo.earlier_bills:
        goods = {"name": "Goods", "quantity": 1, "price_unit": format_money(bill.amount)}
        day = case.truth.invoice_date - timedelta(days=bill.days_before)
        created += _ensure_bill(odoo, vendor_id, bill.invoice_number, day, [goods])
    return created


def product_codes(case: Case) -> list[str]:
    """The printed SKU, or a neutral code if the invoice shows none."""
    number = case.case_id.removeprefix("case-")
    return [line.sku or f"P{number}{i:02}" for i, line in enumerate(case.truth.lines, start=1)]


def delete_draft_bills(odoo: OdooClient, cases: list[Case]) -> int:
    domain = [
        ["partner_id.name", "in", [case.truth.vendor_name for case in cases]],
        ["move_type", "=", "in_invoice"],
        ["state", "=", "draft"],
    ]
    bill_ids: list[int] = odoo.execute("account.move", "search", domain)
    if bill_ids:
        odoo.execute("account.move", "unlink", bill_ids)
    return len(bill_ids)


def _ensure(
    odoo: OdooClient, model: str, domain: list[Any], values: dict[str, Any]
) -> tuple[int, int]:
    """Return the id of the only match, creating it if there is none, and 1 if it is new."""
    ids: list[int] = odoo.execute(model, "search", domain)
    if len(ids) > 1:
        raise RuntimeError(f"{model} has {len(ids)} records for {domain}, expected at most 1")
    if ids:
        return ids[0], 0
    return odoo.execute(model, "create", values), 1


def _ensure_vendor(odoo: OdooClient, case: Case) -> tuple[int, int]:
    name = case.truth.vendor_name
    values = {"name": name, "is_company": True, "supplier_rank": 1}
    domain = [["name", "=", name], ["is_company", "=", True]]
    vendor_id, created = _ensure(odoo, "res.partner", domain, values)
    for account in case.odoo.vendor_bank_accounts:
        domain = [["partner_id", "=", vendor_id], ["acc_number", "=", account]]
        values = {"partner_id": vendor_id, "acc_number": account}
        created += _ensure(odoo, "res.partner.bank", domain, values)[1]
    return vendor_id, created


def _ensure_order(
    odoo: OdooClient, case: Case, vendor_id: int, product_ids: list[int]
) -> tuple[int, int]:
    lines = [
        (
            0,
            0,
            {
                "product_id": product_id,
                "name": line.description,
                "product_qty": str(ordered.qty),
                "price_unit": format_money(ordered.unit_price),
                "taxes_id": NO_TAX,
            },
        )
        for product_id, line, ordered in zip(
            product_ids, case.truth.lines, case.po_lines(), strict=True
        )
    ]
    values = {
        "name": case.truth.po_number,
        "partner_id": vendor_id,
        "date_order": _timestamp(case.truth.invoice_date - timedelta(days=21)),
        "notes": order_tag(case),
        "order_line": lines,
    }
    domain = [["name", "=", case.truth.po_number]]
    order_id, created = _ensure(odoo, "purchase.order", domain, values)
    state = odoo.search_read("purchase.order", [["id", "=", order_id]], ["state"])[0]["state"]
    if state == "draft":
        odoo.execute("purchase.order", "button_confirm", [order_id])
    return order_id, created


def order_tag(case: Case) -> str:
    """Department and urgency, in the format of docs/03-contracts-mcp.md, Section 1.1."""
    urgent = "true" if case.odoo.is_urgent else "false"
    return f"department={case.odoo.department}; is_urgent={urgent}"


def _add_receipts(odoo: OdooClient, case: Case, order_id: int, product_ids: list[int]) -> int:
    done = len(_pickings(odoo, order_id, done=True))
    missing = case.receipts()[done:]
    for number, quantities in enumerate(missing, start=done):
        (picking,) = _pickings(odoo, order_id, done=False)
        received = dict(zip(product_ids, quantities, strict=True))
        moves = odoo.search_read("stock.move", [["picking_id", "=", picking["id"]]], ["product_id"])
        for move in moves:
            quantity = received[move["product_id"][0]]
            values = {"quantity": str(quantity), "picked": quantity > 0}
            odoo.execute("stock.move", "write", [move["id"]], values)
        # Without a question to the user, Odoo keeps the rest open for the next receipt.
        odoo.execute(
            "stock.picking", "button_validate", [picking["id"]], context={"skip_backorder": True}
        )
        received_on = case.truth.invoice_date - timedelta(days=7 - number)
        odoo.execute(
            "stock.picking", "write", [picking["id"]], {"date_done": _timestamp(received_on)}
        )
    return len(missing)


def _pickings(odoo: OdooClient, order_id: int, *, done: bool) -> list[dict[str, Any]]:
    state = ["state", "=", "done"] if done else ["state", "not in", ["done", "cancel"]]
    domain = [["purchase_id", "=", order_id], state]
    return odoo.search_read("stock.picking", domain, ["name"], order="id")


def _ensure_same_bill(odoo: OdooClient, case: Case, vendor_id: int, order_id: int) -> int:
    """The invoice of the case itself, as somebody has already entered it."""
    order_lines = odoo.search_read(
        "purchase.order.line", [["order_id", "=", order_id]], ["product_id"], order="id"
    )
    lines = [
        {
            "product_id": order_line["product_id"][0],
            "purchase_line_id": order_line["id"],
            "quantity": str(ordered.qty),
            "price_unit": format_money(ordered.unit_price),
        }
        for order_line, ordered in zip(order_lines, case.po_lines(), strict=True)
    ]
    truth = case.truth
    return _ensure_bill(
        odoo, vendor_id, truth.invoice_number, truth.invoice_date, lines, truth.po_number
    )


def _ensure_bill(
    odoo: OdooClient,
    vendor_id: int,
    reference: str,
    day: date,
    lines: list[dict[str, Any]],
    po_number: str | None = None,
) -> int:
    values = {
        "move_type": "in_invoice",
        "partner_id": vendor_id,
        "ref": reference,
        "invoice_date": day.isoformat(),
        "invoice_origin": po_number or False,
        "invoice_line_ids": [(0, 0, line | {"tax_ids": NO_TAX}) for line in lines],
    }
    domain = [["partner_id", "=", vendor_id], ["ref", "=", reference]]
    return _ensure(odoo, "account.move", domain, values)[1]


def _timestamp(day: date) -> str:
    return f"{day.isoformat()} 09:00:00"


def verify_case(odoo: OdooClient, case: Case) -> list[str]:
    """Read the case back from Odoo and describe every difference from the manifest."""
    return [
        f"{name}: expected {expected}, found {found}"
        for name, expected, found in _compare(odoo, case)
        if expected != found
    ]


def _compare(odoo: OdooClient, case: Case) -> Iterator[tuple[str, Any, Any]]:
    truth, codes = case.truth, product_codes(case)
    orders = odoo.search_read(
        "purchase.order",
        [["name", "=", truth.po_number]],
        ["partner_id", "state", "notes", "amount_total", "currency_id"],
    )
    yield "orders", 1, len(orders)
    order = orders[0]
    vendor_id, vendor_name = order["partner_id"]
    yield "vendor", truth.vendor_name, vendor_name
    yield "order state", "purchase", order["state"]
    yield "currency", truth.currency, order["currency_id"][1]
    yield "order tag", True, order_tag(case) in order["notes"]
    total = sum((line.qty * line.unit_price for line in case.po_lines()), Decimal(0))
    yield "order total", total, to_decimal(order["amount_total"])

    accounts = odoo.search_read(
        "res.partner.bank", [["partner_id", "=", vendor_id]], ["acc_number"]
    )
    expected_accounts = sorted(case.odoo.vendor_bank_accounts)
    yield "bank accounts", expected_accounts, sorted(row["acc_number"] for row in accounts)

    products = odoo.search_read(
        "product.product", [["default_code", "in", codes]], ["default_code", "name"]
    )
    code_of = {row["id"]: row["default_code"] for row in products}
    names = {row["default_code"]: row["name"] for row in products}
    yield "products", dict(zip(codes, (x.description for x in truth.lines), strict=True)), names

    order_lines = odoo.search_read(
        "purchase.order.line",
        [["order_id", "=", order["id"]]],
        ["product_id", "product_qty", "price_unit"],
        order="id",
    )
    yield (
        "order lines",
        [(c, x.qty, x.unit_price) for c, x in zip(codes, case.po_lines(), strict=True)],
        [
            (
                code_of.get(row["product_id"][0]),
                to_decimal(row["product_qty"]),
                to_decimal(row["price_unit"]),
            )
            for row in order_lines
        ],
    )

    receipts = []
    for picking in _pickings(odoo, order["id"], done=True):
        moves = odoo.search_read(
            "stock.move",
            [["picking_id", "=", picking["id"]], ["state", "=", "done"]],
            ["product_id", "quantity"],
        )
        quantities = {code_of.get(m["product_id"][0]): to_decimal(m["quantity"]) for m in moves}
        receipts.append([quantities.get(code, Decimal(0)) for code in codes])
    yield "receipts", case.receipts(), receipts

    bills = odoo.search_read(
        "account.move",
        [["partner_id", "=", vendor_id], ["move_type", "=", "in_invoice"]],
        ["ref", "state", "invoice_origin", "amount_total", "invoice_date"],
    )
    expected_bills: list[tuple[Any, ...]] = [
        (day.isoformat(), bill.invoice_number, "draft", False, bill.amount)
        for day, bill in zip(case.bill_dates()[1:], case.odoo.earlier_bills, strict=True)
    ]
    if case.odoo.already_billed:
        same = (truth.invoice_date.isoformat(), truth.invoice_number)
        expected_bills.append((*same, "draft", truth.po_number, total))
    yield (
        "bills",
        sorted(expected_bills, key=str),
        sorted(
            (
                (
                    bill["invoice_date"],
                    bill["ref"],
                    bill["state"],
                    bill["invoice_origin"],
                    to_decimal(bill["amount_total"]),
                )
                for bill in bills
                if _matters(bill, case)
            ),
            key=str,
        ),
    )


def _matters(bill: dict[str, Any], case: Case) -> bool:
    """Whether the bill can change the result of the case; the vendor may have other cases."""
    truth = case.truth
    numbers = [truth.invoice_number, *(b.invoice_number for b in case.odoo.earlier_bills)]
    if bill["ref"] in numbers or bill["invoice_origin"] == truth.po_number:
        return True
    if not bill["invoice_date"]:
        return True  # the split check counts a bill without a date, too
    distance = date.fromisoformat(bill["invoice_date"]) - truth.invoice_date
    return abs(distance.days) <= SPLIT_WINDOW


if __name__ == "__main__":
    sys.exit(main())
