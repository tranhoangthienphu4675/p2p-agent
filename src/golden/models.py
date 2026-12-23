"""Golden dataset manifest: the ground truth of each case and the edits printed on its image."""

import re
from datetime import date
from decimal import Decimal
from typing import Annotated, Literal, Self

from pydantic import Field, StringConstraints, model_validator

from shared.types import ContractModel, Money, format_money

Text = Annotated[str, StringConstraints(min_length=1)]
Scenario = Literal["S1", "S2", "S3", "S4", "S5", "S6", "S7", "S8a", "S8b", "S9", "S10"]
Decision = Literal[
    "AUTO_APPROVED", "PENDING_APPROVAL", "PENDING_DISPUTE", "ESCALATED_FRAUD", "REJECTED_DUPLICATE"
]
HitlReason = Literal[
    "LINE_MAPPING_CONFIRM",
    "MISSING_PO",
    "VENDOR_NOT_FOUND",
    "VENDOR_INACTIVE",
    "VARIANCE_APPROVAL",
    "INSUFFICIENT_POLICY_EVIDENCE",
]


class InvoiceLine(ContractModel):
    sku: str | None = None
    description: Text
    qty: Money
    unit_price: Money
    amount: Money

    @model_validator(mode="after")
    def _check_amount(self) -> Self:
        if self.qty * self.unit_price != self.amount:
            raise ValueError(f"{self.description!r}: qty * unit_price != amount")
        return self


class InvoiceTruth(ContractModel):
    """What the finished image must show."""

    vendor_name: Text
    invoice_number: Text
    invoice_date: date
    po_number: Text | None
    bank_account: Text | None
    currency: Text
    lines: Annotated[list[InvoiceLine], Field(min_length=1)]
    total_amount: Money

    @model_validator(mode="after")
    def _check_total(self) -> Self:
        if sum(line.amount for line in self.lines) != self.total_amount:
            raise ValueError("line amounts do not add up to total_amount")
        return self

    def printed(self) -> dict[str, str]:
        """Header values as printed, also usable as `{name}` in the new text of an edit."""
        values = {
            "vendor_name": self.vendor_name,
            "invoice_number": self.invoice_number,
            "invoice_date": self.invoice_date.strftime("%d-%b-%Y"),
            "total_amount": format_money(self.total_amount),
        }
        if self.po_number is not None:
            values["po_number"] = self.po_number
        if self.bank_account is not None:
            values["bank_account"] = self.bank_account
        return values


class PoLine(ContractModel):
    """A purchase order line, in the order of the invoice lines."""

    qty: Money
    unit_price: Money


class OdooState(ContractModel):
    """How the Odoo records differ from the invoice. The defaults give a clean three-way match."""

    vendor_bank_accounts: Annotated[list[Text], Field(min_length=1)]
    department: Literal["PROD", "IT", "FIN"] = "FIN"
    is_urgent: bool = False
    # Set only when the order differs from the invoice in price or unit of measure.
    po_lines: list[PoLine] | None = None
    # Received quantity per receipt and line, in order units; null means one full receipt.
    receipts: list[list[Money]] | None = None
    # The same invoice was already entered as a vendor bill.
    already_billed: bool = False


class Edit(ContractModel):
    """Replace one labelled text of the source image, or erase it if `new_text` is null."""

    old_text: Text
    new_text: Text | None
    bold: bool


class Addition(ContractModel):
    """Print a new text on an empty area; (x, y) is the top left corner of the text."""

    text: Text
    x: int
    y: int
    size: Annotated[float, Field(gt=0)]
    bold: bool


class Case(ContractModel):
    case_id: Annotated[str, StringConstraints(pattern=r"^case-[0-9]{3}$")]
    source: Annotated[str, StringConstraints(pattern=r"^(train|test)/[0-9]+$")]
    scenario: Scenario
    decision: Decision
    hitl_reason: HitlReason | None = None
    truth: InvoiceTruth
    odoo: OdooState
    edits: list[Edit] = []
    additions: list[Addition] = []

    @model_validator(mode="after")
    def _check_consistent(self) -> Self:
        if (self.hitl_reason is not None) != (self.decision == "PENDING_APPROVAL"):
            raise ValueError("hitl_reason goes with PENDING_APPROVAL, and only with it")
        lengths = {len(self.po_lines()), *(len(receipt) for receipt in self.receipts())}
        if lengths != {len(self.truth.lines)}:
            raise ValueError("po_lines and each receipt must have one entry per invoice line")
        return self

    def po_lines(self) -> list[PoLine]:
        if self.odoo.po_lines is not None:
            return self.odoo.po_lines
        return [PoLine(qty=line.qty, unit_price=line.unit_price) for line in self.truth.lines]

    def receipts(self) -> list[list[Decimal]]:
        if self.odoo.receipts is not None:
            return self.odoo.receipts
        return [[line.qty for line in self.po_lines()]]


class Manifest(ContractModel):
    cases: list[Case]

    @model_validator(mode="after")
    def _check_unique(self) -> Self:
        for name in ("case_id", "source"):
            values = [getattr(case, name) for case in self.cases]
            if len(values) != len(set(values)):
                raise ValueError(f"{name} must be unique")
        return self


def contains_value(text: str, value: str) -> bool:
    """Whether `value` stands alone in `text`: "77.45" is not in "677.45"."""
    return re.search(rf"(?<![\w.,-]){re.escape(value)}(?![\w,-]|\.\w)", text) is not None
