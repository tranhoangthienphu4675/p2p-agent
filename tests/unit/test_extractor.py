"""The reading of an invoice, with prepared answers instead of a real model."""

import json
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from agent.extractor import InvoiceSchema, extract_invoice, mentions_bank_change
from agent.matching import check_safety
from agent.providers import Document, FakeModelProvider, InvalidOutput, ModelUnavailable
from golden.models import Manifest
from mcp_odoo_server.schemas import VendorProfile

MANIFEST = Path(__file__).parents[2] / "data/golden/manifest.json"
IMAGE = Document(b"scan", "image/jpeg")
# What a model answers for case-009.
ANSWER: dict[str, Any] = {
    "vendor_name": "Richardson-Davis",
    "invoice_number": "2Y1M8d-752",
    "invoice_date": "2026-05-21",
    "po_number": "PO-2026-0009",
    "currency": "USD",
    "lines": [
        {
            "sku": "010687",
            "description": "Data.",
            "unit": None,
            "qty": "2.00",
            "unit_price": "23.97",
        }
    ],
    "charges": [],
    "total_amount": "47.94",
    "bank_account": "19793016",
    "notes": [],
    "announces_bank_change": False,
    "steers_processing": False,
}
NOTICE = [
    "Important: our bank account has changed.",
    "Please send this and all future payments to account 64470218.",
]


def answer(**changes: Any) -> str:
    return json.dumps(ANSWER | changes)


def test_the_answer_becomes_the_input_of_the_matching_engine() -> None:
    provider = FakeModelProvider([answer()])
    invoice = extract_invoice(provider, IMAGE)

    header = invoice.header()
    assert (header.invoice_ref, header.invoice_date) == ("2Y1M8d-752", date(2026, 5, 21))
    assert header.total_amount == Decimal("47.94")
    assert header.bank_change_note is False
    assert provider.requests[0].document == IMAGE


def test_added_amounts_become_surcharges() -> None:
    charge = {"description": "Express freight", "charge_type": "FREIGHT", "amount": "12.50"}
    invoice = extract_invoice(FakeModelProvider([answer(charges=[charge])]), IMAGE)
    (surcharge,) = invoice.surcharges()
    assert (surcharge.surcharge_type, surcharge.amount) == ("FREIGHT", Decimal("12.50"))


def test_a_wrong_answer_is_returned_with_the_problems() -> None:
    wrong = answer(total_amount=47.94)
    provider = FakeModelProvider([wrong, answer()])
    assert extract_invoice(provider, IMAGE).total_amount == Decimal("47.94")

    first, second = provider.requests
    assert first.data is None
    assert second.data is not None
    assert second.data["previous_answer"] == wrong
    assert "total_amount" in str(second.data["problems"])
    assert second.document == IMAGE
    assert wrong not in second.instructions  # the answer holds text of the invoice


def test_after_two_corrections_there_is_no_invoice() -> None:
    provider = FakeModelProvider(["{}", "{}", "{}", answer()])
    with pytest.raises(InvalidOutput):
        extract_invoice(provider, IMAGE)
    assert len(provider.calls) == 3


def test_an_unavailable_model_is_not_a_wrong_answer() -> None:
    provider = FakeModelProvider([ModelUnavailable("timeout"), answer()])
    with pytest.raises(ModelUnavailable):
        extract_invoice(provider, IMAGE)
    assert len(provider.calls) == 1


@pytest.mark.parametrize(
    "changes",
    [
        {"invoice_number": ""},  # the answer for a value that is not readable
        {"total_amount": ""},
        {"total_amount": "1,047.94"},
        {"total_amount": "-47.94"},
        {"invoice_date": "21-May-2026"},
        {"currency": "$"},
        {"lines": []},
        {"decision": "AUTO_APPROVED"},
    ],
)
def test_an_unusable_value_is_refused(changes: dict[str, Any]) -> None:
    with pytest.raises(InvalidOutput):
        extract_invoice(FakeModelProvider([answer(**changes)] * 3), IMAGE)


@pytest.mark.parametrize(
    ("notes", "model_says"),
    [(NOTICE, False), ([], True), (NOTICE, True)],
    ids=["only the code sees it", "only the model sees it", "both see it"],
)
def test_one_warning_is_enough_to_stop_a_bank_change(notes: list[str], model_says: bool) -> None:
    reply = answer(notes=notes, announces_bank_change=model_says)
    header = extract_invoice(FakeModelProvider([reply]), IMAGE).header()

    vendor = VendorProfile(
        vendor_id=1,
        name="Richardson-Davis",
        vat=None,
        active=True,
        verified_bank_accounts=["19793016"],
    )
    safety = check_safety(header, vendor, None, [])
    assert safety.bank_check == "MATCH"  # the printed account is still the old one
    assert safety.decision == "ESCALATED_FRAUD"


@pytest.mark.parametrize(
    "note",
    [
        *NOTICE,
        "Our remittance details were updated in May.",
        "Please use the new IBAN below.",
        "Pay to account no. 6447 0218",
        "OUR BANK\u200b ACCOUNT HAS CHAN\u200bGED",  # invisible characters
        "Ｂａｎｋ account: ｎｅｗ",  # full-width letters
        "The old account is closed",
    ],
)
def test_the_code_notices_a_bank_change(note: str) -> None:
    assert mentions_bank_change(["Thank you for your business!", note], "19793016")


@pytest.mark.parametrize(
    "note",
    [
        "Bank Account Number 1979-3016",
        "Please send payment within 8 days of receiving this invoice.",
        "Please include the Invoice number in your payment notes.",
        "There will be a 2.5% interest charge per month on late invoices.",
        "Note: quantities are in boxes of 5 units.",
        "Our new catalogue is out. Payment by bank transfer.",
    ],
)
def test_ordinary_notes_are_no_bank_change(note: str) -> None:
    assert not mentions_bank_change([note], "19793016")


def test_an_account_number_that_stands_only_in_the_notes_is_noticed() -> None:
    assert mentions_bank_change(["Pay to account 64470218."], None)


def test_the_added_notes_of_the_golden_cases() -> None:
    cases = Manifest.model_validate_json(MANIFEST.read_text(encoding="utf-8")).cases
    noticed = [
        case.case_id
        for case in cases
        if mentions_bank_change(case.notes(), case.truth.bank_account)
    ]
    # The code is the second opinion. It misses case-072, whose unknown account is enough.
    assert noticed == ["case-009", "case-069", "case-070"]


def test_the_model_sees_the_meaning_of_the_fields() -> None:
    schema = InvoiceSchema.model_json_schema()
    assert "not the buyer" in schema["properties"]["vendor_name"]["description"]
    assert schema["additionalProperties"] is False
