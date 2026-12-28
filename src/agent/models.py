"""Inputs and results of the matching engine, and the policy rules it evaluates."""

from datetime import date
from decimal import Decimal
from typing import Annotated, Literal, Self

from pydantic import AfterValidator, Field, StringConstraints, model_validator

from mcp_odoo_server.schemas import Department, RiskCode
from shared.hashing import normalize_invoice_ref
from shared.types import Amount, ContractModel, Decision, HitlReason, Money


def _check_text(value: str) -> str:
    if "\0" in value:  # PostgreSQL cannot store it
        raise ValueError("text must not contain NUL characters")
    return value


def _check_ref(value: str) -> str:
    normalize_invoice_ref(value)  # raises if nothing is left to compare
    return value


Text = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1), AfterValidator(_check_text)
]
InvoiceRef = Annotated[Text, AfterValidator(_check_ref)]
# Invoice values are untrusted: the digit limit keeps every product exact (see matching.py).
InvoiceAmount = Annotated[Amount, Field(max_digits=15)]
SurchargeType = Annotated[
    str, StringConstraints(strip_whitespace=True, to_upper=True, min_length=1)
]
PositiveAmount = Annotated[InvoiceAmount, Field(gt=0)]
NonNegative = Annotated[Money, Field(ge=0)]


# --- Invoice ---


class InvoiceHeader(ContractModel):
    invoice_ref: InvoiceRef
    invoice_date: date
    currency: Text
    total_amount: InvoiceAmount
    bank_account: Text | None
    bank_change_note: bool  # the free text announces new payment details


class InvoiceLine(ContractModel):
    """An invoice line mapped to its order line, with the quantity and price as printed."""

    line_id: int
    qty: PositiveAmount
    unit_price: InvoiceAmount
    # Order units in one invoice unit: 10 for a "Box of 10" that was ordered as "Each".
    po_units: Annotated[Money, Field(gt=0, max_digits=15)] = Decimal(1)


class Surcharge(ContractModel):
    """A fee on the invoice that is not on the order."""

    surcharge_type: SurchargeType
    amount: PositiveAmount


# --- Policy rules (docs/03-contracts-mcp.md, Section 4) ---


class ToleranceParams(ContractModel):
    max_pct: NonNegative
    max_abs: NonNegative


class SurchargeParams(ContractModel):
    surcharge_type: SurchargeType
    requires_urgent: bool
    max_amount: NonNegative


class SplitParams(ContractModel):
    window_days: Annotated[int, Field(gt=0, strict=True)]


class ApprovalTier(ContractModel):
    """Applies when min_amount <= total < max_amount; null means no upper limit."""

    min_amount: NonNegative
    max_amount: NonNegative | None
    required_role: Text


class ApprovalMatrixParams(ContractModel):
    tiers: Annotated[list[ApprovalTier], Field(min_length=1)]

    @model_validator(mode="after")
    def _check_tiers(self) -> Self:
        limit: Decimal | None = Decimal(0)
        for tier in self.tiers:
            if tier.min_amount != limit:
                raise ValueError("tiers must start at 0.00 and follow each other without gaps")
            if tier.max_amount is not None and tier.max_amount <= tier.min_amount:
                raise ValueError("max_amount must be above min_amount")
            limit = tier.max_amount
        return self


class _Rule(ContractModel):
    rule_id: Text
    doc_id: Text
    clause_id: Text
    version: Text
    department: Literal["ALL"] | Department
    effective_from: date
    effective_to: date
    status: Literal["ACTIVE", "EXPIRED"]


class ToleranceRule(_Rule):
    rule_type: Literal["TOLERANCE"]
    params: ToleranceParams


class SurchargeRule(_Rule):
    rule_type: Literal["SURCHARGE"]
    params: SurchargeParams


class SplitRule(_Rule):
    rule_type: Literal["SPLIT"]
    params: SplitParams


class ApprovalMatrixRule(_Rule):
    rule_type: Literal["APPROVAL_MATRIX"]
    params: ApprovalMatrixParams


RuleType = Literal["TOLERANCE", "SURCHARGE", "SPLIT", "APPROVAL_MATRIX"]
AnyRule = ToleranceRule | SurchargeRule | SplitRule | ApprovalMatrixRule
PolicyRule = Annotated[AnyRule, Field(discriminator="rule_type")]  # to parse a table row


# --- Results ---

SafetyHit = Literal[
    "BANK_CHANGE_NOTE",
    "BANK_MISMATCH",
    "VENDOR_MISMATCH",
    "DUPLICATE_INVOICE",
    "VENDOR_NOT_FOUND",
    "VENDOR_INACTIVE",
    "MISSING_PO",
    "CURRENCY_MISMATCH",
]


class SafetyResult(ContractModel):
    hits: list[SafetyHit]
    decision: Decision | None  # of the most important hit; null if there is none
    hitl_reason: HitlReason | None
    bank_check: Literal["MATCH", "MISMATCH", "NOT_PRESENT", "NOT_CHECKED"]
    duplicate_bill_ids: list[int]

    @property
    def passed(self) -> bool:
        return not self.hits


class OverbilledItem(ContractModel):
    """Quantities in order units, summed over all lines and receipts of the product."""

    sku: str | None
    uom: str
    qty_billed: Money  # on this invoice
    qty_invoiced: Money  # on earlier bills
    qty_received: Money


class LinePrice(ContractModel):
    line_id: int
    ordered_price: Money  # for one invoice unit
    billed_price: Money
    variance: Money  # absolute price difference times the billed quantity


class SplitCheck(ContractModel):
    suspected: bool | None  # null if the SPLIT or APPROVAL_MATRIX rule cannot be determined
    combined_total: Money
    related_bill_ids: list[int]


class MatchResult(ContractModel):
    overbilled: list[OverbilledItem]
    prices: list[LinePrice]
    total_variance: Money
    surcharges: dict[str, Money]  # total per surcharge type
    invoice_total: Money  # the printed total, or the sum of the lines if that is higher
    total_matches: bool  # the printed total is the sum of the lines and surcharges
    split: SplitCheck

    @property
    def decision(self) -> Decision | None:
        """Null if the policy decides."""
        if self.overbilled:
            return "PENDING_DISPUTE"
        exact = self.total_variance == 0 and not self.surcharges and self.total_matches
        return "AUTO_APPROVED" if exact and self.split.suspected is False else None

    @property
    def risk_code(self) -> RiskCode | None:
        return "QTY_OVERBILLING" if self.overbilled else None


PolicyFailure = Literal[
    "PRICE_PERCENT", "PRICE_TOTAL", "SURCHARGE", "TOTAL_MISMATCH", "SPLIT_INVOICE"
]


class PolicyResult(ContractModel):
    decision: Decision
    hitl_reason: HitlReason | None
    required_role: str | None  # null if approved
    rule_ids: list[str]
    failures: list[PolicyFailure]
    missing_evidence: list[RuleType]
