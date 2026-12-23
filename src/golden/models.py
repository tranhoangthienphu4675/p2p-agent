"""Golden dataset manifest: the ground truth of each case and the edits printed on its image."""

import re
from datetime import date
from typing import Annotated, Self

from pydantic import Field, StringConstraints, model_validator

from shared.types import ContractModel, Money, format_money

Text = Annotated[str, StringConstraints(min_length=1)]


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
        return values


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
    truth: InvoiceTruth
    edits: list[Edit] = []
    additions: list[Addition] = []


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
