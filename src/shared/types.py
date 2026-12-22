"""Base model and money type for every JSON contract."""

import re
from decimal import Decimal
from typing import Annotated, Any

from pydantic import BaseModel, BeforeValidator, ConfigDict, PlainSerializer, WithJsonSchema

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
