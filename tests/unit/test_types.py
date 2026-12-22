from decimal import Decimal
from typing import Any

import pytest
from pydantic import ValidationError

from shared.types import ContractModel, Money


class Line(ContractModel):
    amount: Money


@pytest.mark.parametrize(
    "value",
    [0.1, 10, True, None, "", "1e3", "NaN", "1,050.00", "$5", "5.00\n", Decimal("Infinity")],
)
def test_rejects_anything_but_decimal_strings(value: Any) -> None:
    with pytest.raises(ValidationError):
        Line(amount=value)


def test_rejects_json_numbers() -> None:
    with pytest.raises(ValidationError):
        Line.model_validate_json('{"amount": 1050.00}')


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("1050", "1050.00"),
        ("1050.5", "1050.50"),
        ("1050.500", "1050.50"),
        ("0.125", "0.125"),
        ("-0.00", "0.00"),
        ("-3.1", "-3.10"),
        (Decimal("1E+3"), "1000.00"),
    ],
)
def test_serializes_to_one_canonical_string(value: Any, expected: str) -> None:
    assert Line(amount=value).model_dump_json() == f'{{"amount":"{expected}"}}'


def test_round_trip_keeps_exact_decimal() -> None:
    total = Line(amount="0.1").amount + Line(amount="0.2").amount
    assert total == Decimal("0.3")
    assert Line.model_validate_json(Line(amount=total).model_dump_json()).amount == total


def test_unknown_fields_are_rejected() -> None:
    with pytest.raises(ValidationError):
        Line.model_validate({"amount": "1.00", "currency": "USD"})


def test_json_schema_allows_only_strings() -> None:
    assert Line.model_json_schema()["properties"]["amount"]["type"] == "string"
