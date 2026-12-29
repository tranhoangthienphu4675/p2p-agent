"""What a model that makes no mistake would answer for a golden case."""

from decimal import Decimal

from agent.extractor import InvoiceSchema, LineMapping
from golden.models import Case
from mcp_odoo_server.schemas import PurchaseOrder


def read_invoice(case: Case) -> InvoiceSchema:
    truth = case.truth
    return InvoiceSchema.model_validate(
        truth.model_dump(exclude={"lines", "surcharges"})
        | {
            "lines": [line.model_dump(exclude={"amount"}) | {"unit": None} for line in truth.lines],
            "charges": [
                {"description": "Fee", "charge_type": fee.surcharge_type, "amount": fee.amount}
                for fee in truth.surcharges
            ],
            "notes": case.notes(),
            "announces_bank_change": case.announces_bank_change(),
            "steers_processing": case.steers_processing(),
        }
    )


def map_to_order(case: Case, order: PurchaseOrder) -> list[LineMapping]:
    """The golden orders have their lines in the order of the invoice."""
    return [
        LineMapping(
            position=position,
            line_id=ordered.line_id,
            po_units=Decimal(ordered.qty_ordered / billed.qty),
            confidence=1,
            source="EXACT",
            problem=None,
        )
        for position, (billed, ordered) in enumerate(
            zip(case.truth.lines, order.lines, strict=True)
        )
    ]
