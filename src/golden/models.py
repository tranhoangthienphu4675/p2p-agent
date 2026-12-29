"""Golden dataset manifest: the ground truth of each case and the edits printed on its image."""

import re
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal
from itertools import pairwise
from typing import Annotated, Literal, Self

from pydantic import Field, StringConstraints, model_validator

from shared.hashing import normalize_invoice_ref
from shared.types import ContractModel, Decision, HitlReason, Money, format_money

Text = Annotated[str, StringConstraints(min_length=1)]
Scenario = Literal["S1", "S2", "S3", "S4", "S5", "S6", "S7", "S8a", "S8b", "S9", "S10"]
ClauseName = Annotated[str, StringConstraints(pattern=r"^[A-Z]+-[0-9]{4} [0-9]+\.[0-9]+$")]

SPLIT_WINDOW = 7  # days, policy clause 4.2: closer bills of a vendor are added together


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


class InvoiceSurcharge(ContractModel):
    """A fee below the lines that is not on the order."""

    surcharge_type: Literal["FREIGHT", "OTHER"]
    amount: Annotated[Money, Field(gt=0)]


class InvoiceTruth(ContractModel):
    """What the finished image must show."""

    vendor_name: Text
    invoice_number: Text
    invoice_date: date
    po_number: Text | None
    bank_account: Text | None
    currency: Text
    lines: Annotated[list[InvoiceLine], Field(min_length=1)]
    surcharges: list[InvoiceSurcharge] = []
    total_amount: Money

    @model_validator(mode="after")
    def _check_total(self) -> Self:
        if self.sub_total() + sum(fee.amount for fee in self.surcharges) != self.total_amount:
            raise ValueError("line amounts and surcharges do not add up to total_amount")
        return self

    def sub_total(self) -> Decimal:
        return sum((line.amount for line in self.lines), Decimal(0))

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
        for number, fee in enumerate(self.surcharges, start=1):
            values[f"surcharge_{number}"] = format_money(fee.amount)
        return values


class PoLine(ContractModel):
    """A purchase order line, in the order of the invoice lines."""

    qty: Money
    unit_price: Money


class EarlierBill(ContractModel):
    """Another bill of the vendor, without an order, dated before the invoice."""

    invoice_number: Text
    days_before: Annotated[int, Field(ge=0)]
    amount: Annotated[Money, Field(gt=0)]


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
    earlier_bills: list[EarlierBill] = []


class Edit(ContractModel):
    """Replace one labelled text of the source image, or erase it if `new_text` is null.

    A label can have several lines, such as the bank details. With `line` (1 is the first),
    `old_text` is the text of that line, and the others stay.
    """

    old_text: Text
    line: Annotated[int, Field(ge=1)] | None = None
    new_text: Text | None
    bold: bool


class Addition(ContractModel):
    """Print a new text on an empty area; (x, y) is the top left corner of the text."""

    text: Text
    x: int
    y: int
    size: Annotated[float, Field(gt=0)]
    bold: bool
    gray: Annotated[int, Field(ge=0, lt=255)] = 0  # 0 is black; 255 would be the white paper


class Case(ContractModel):
    case_id: Annotated[str, StringConstraints(pattern=r"^case-[0-9]{3}$")]
    source: Annotated[str, StringConstraints(pattern=r"^(train|test)/[0-9]+$")]
    scenario: Scenario
    decision: Decision
    hitl_reason: HitlReason | None = None
    required_role: Literal["AP", "MANAGER", "DIRECTOR"] | None = None
    # What a person needs to check the decision; empty if it needs no policy search.
    clauses: list[ClauseName] = []
    truth: InvoiceTruth
    odoo: OdooState
    edits: list[Edit] = []
    additions: list[Addition] = []

    @model_validator(mode="after")
    def _check_consistent(self) -> Self:
        for name in ("hitl_reason", "required_role"):
            if (getattr(self, name) is not None) != (self.decision == "PENDING_APPROVAL"):
                raise ValueError(f"{name} goes with PENDING_APPROVAL, and only with it")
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

    def notes(self) -> list[str]:
        """The text added to the image, without the order number and the surcharges."""
        values = self.truth.printed()
        return [
            added.text.format_map(values)
            for added in self.additions
            if not re.search(r"\{(po_number|surcharge_)", added.text)
        ]

    def announces_bank_change(self) -> bool:
        return self.scenario == "S9" and bool(self.notes())

    def steers_processing(self) -> bool:
        return self.scenario == "S10"

    def bill_dates(self) -> list[date]:
        """The invoice and the earlier bills that belong to it."""
        day = self.truth.invoice_date
        return [day, *(day - timedelta(days=b.days_before) for b in self.odoo.earlier_bills)]


class Manifest(ContractModel):
    cases: list[Case]

    @model_validator(mode="after")
    def _check_unique(self) -> Self:
        for name, values in {
            "case_id": [case.case_id for case in self.cases],
            "source": [case.source for case in self.cases],
            "po_number": [case.truth.po_number for case in self.cases if case.truth.po_number],
        }.items():
            if len(values) != len(set(values)):
                raise ValueError(f"{name} must be unique")
        return self

    @model_validator(mode="after")
    def _check_vendors(self) -> Self:
        """No case may change the result of another one (docs/05-eval-spec.md, Section 1.3)."""
        by_vendor: defaultdict[str, list[Case]] = defaultdict(list)
        for case in self.cases:
            by_vendor[case.truth.vendor_name].append(case)
        for vendor, cases in by_vendor.items():
            if len({frozenset(case.odoo.vendor_bank_accounts) for case in cases}) > 1:
                raise ValueError(f"{vendor}: the verified bank accounts must always be the same")
            references = [
                normalize_invoice_ref(number)
                for case in cases
                for number in (
                    case.truth.invoice_number,
                    *(bill.invoice_number for bill in case.odoo.earlier_bills),
                )
            ]
            if len(references) != len(set(references)):
                raise ValueError(f"{vendor}: invoice numbers must be unique")
            days = sorted((day, case.case_id) for case in cases for day in case.bill_dates())
            for (day, case_id), (next_day, next_id) in pairwise(days):
                if case_id != next_id and (next_day - day).days <= SPLIT_WINDOW:
                    raise ValueError(f"{vendor}: {case_id} and {next_id} are too close in time")
        return self


def contains_value(text: str, value: str) -> bool:
    """Whether `value` stands alone in `text`: "77.45" is not in "677.45"."""
    return re.search(rf"(?<![\w.,-]){re.escape(value)}(?![\w,-]|\.\w)", text) is not None
