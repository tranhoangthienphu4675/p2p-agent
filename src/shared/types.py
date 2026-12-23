"""Base model and money type for every JSON contract."""

import re
from decimal import Decimal
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    PlainSerializer,
    WithJsonSchema,
    field_validator,
)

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

_DECIMAL_STRING = r"^-?[0-9]+(\.[0-9]+)?$"


class ContractModel(BaseModel):
    """Base for contract models: unknown fields are rejected."""

    model_config = ConfigDict(extra="forbid")


def _parse_money(value: Any) -> Decimal:
    """Accept only decimal strings and finite Decimals, never JSON numbers."""
    if isinstance(value, Decimal) and value.is_finite():
        return value
    if isinstance(value, str) and re.fullmatch(_DECIMAL_STRING, value):
        return Decimal(value)
    raise ValueError('money must be a decimal string such as "1050.00"')


def format_money(value: Decimal) -> str:
    """Format with at least two decimals and without rounding.

    Equal amounts always give the same text, so the result is safe to hash.
    """
    whole, _, fraction = f"{value:f}".partition(".")
    text = f"{whole}.{fraction.rstrip('0').ljust(2, '0')}"
    return text.removeprefix("-") if value == 0 else text


Money = Annotated[
    Decimal,
    BeforeValidator(_parse_money),
    PlainSerializer(format_money, return_type=str, when_used="json"),
    WithJsonSchema({"type": "string", "pattern": _DECIMAL_STRING}),
]


def _check_amount(value: Any) -> Decimal:
    """An amount for Odoo, which stores two decimals and would silently round more."""
    try:
        amount = _parse_money(value)
    except ValueError as error:
        raise ValueError(f"INVALID_AMOUNT_FORMAT: {error}") from error
    if amount < 0 or amount != round(amount, 2):
        raise ValueError("INVALID_AMOUNT_FORMAT: amounts are not negative, with at most 2 decimals")
    return amount


Amount = Annotated[Money, BeforeValidator(_check_amount)]


class BillLine(ContractModel):
    """One line of a vendor bill, in the unit of measure of its order line."""

    line_id: int | None  # null only for an approved surcharge
    description: str
    qty: Amount
    unit_price: Amount

    @field_validator("qty")
    @classmethod
    def _check_qty(cls, value: Decimal) -> Decimal:
        if value == 0:
            raise ValueError("INVALID_AMOUNT_FORMAT: qty must be above zero")
        return value
