"""The Approval Brief, with prepared answers instead of a real model."""

import json

import pytest
from test_line_mapping import invoice
from test_matching import bill, evaluate, match, matrix

from agent.brief import open_request_points, policy_points, summarize, verify_grounding
from agent.extractor import LineMapping
from agent.providers import FakeModelProvider, ModelUnavailable
from agent.rag import Citation

POINTS = ["The invoice total is 1,050.00 USD.", "A price differs by 7.16%."]
CLAUSE = Citation(doc_id="GEN-2026", clause_id="3.1", excerpt="No more than 2.00%.")


def reply(summary: str) -> str:
    return json.dumps({"summary": summary})


@pytest.mark.parametrize(
    ("summary", "kept"),
    [
        ("The price is 7.16% higher, and clause 3.1 allows 2%.", True),
        ("The total is 1050 USD.", True),
        ("The total is 1,050.0 USD.", True),
        ("The price is about 7% higher.", False),
        ("The total is 1055.00 USD.", False),
        ("Clause 3.2 applies.", False),
    ],
)
def test_a_summary_with_another_number_is_dropped(summary: str, kept: bool) -> None:
    result = summarize(FakeModelProvider([reply(summary)]), POINTS, [CLAUSE])
    assert result == (summary if kept else None)


@pytest.mark.parametrize("answer", [ModelUnavailable("fake: timeout"), "{}", reply("x" * 801)])
def test_no_usable_summary(answer: str | ModelUnavailable) -> None:
    assert summarize(FakeModelProvider([answer]), POINTS, []) is None


def test_no_call_left() -> None:
    provider = FakeModelProvider([], max_calls=0)
    assert summarize(provider, POINTS, []) is None
    assert not provider.requests


def test_a_number_inside_another_one_does_not_count() -> None:
    assert not verify_grounding("It costs 9.32 USD.", "It costs 19.32 USD.")


def test_points_about_prices_and_charges() -> None:
    matched = match(["10.00", "5.00"], ["10.50", "5.00"], qty="4.00", fees=[("FREIGHT", "40.00")])
    points = policy_points(matched[1], matched[0], evaluate(matched), [])
    text = " ".join(points)
    assert "The invoice total is 102.00 USD." in points
    assert "costs 10.50 USD instead of 10.00 USD per unit (+5.00%)" in text
    assert "For the whole quantity this is 2.00 USD." in text
    assert "5.00 USD instead" not in text  # nothing about a line without a difference
    assert "FREIGHT charge of 40.00 USD that is not on the order. The order is not urgent." in text


def test_points_without_an_order_price() -> None:
    matched = match(["0.00"], ["10.50"])
    text = " ".join(policy_points(matched[1], matched[0], evaluate(matched), []))
    assert "10.50 USD instead of 0.00 USD per unit. For" in text


def test_points_about_related_bills() -> None:
    bills = [bill("4995.00")]
    matched = match(["10.00"], ["10.00"], bills=bills)
    text = " ".join(policy_points(matched[1], matched[0], evaluate(matched), bills))
    assert "bill 7 over 4995.00 USD. The combined total is 5005.00 USD." in text
    assert "higher approver" in text


def test_points_without_a_governing_clause() -> None:
    matched = match(["10.00"], ["10.50"], rules=[matrix()])
    result = evaluate(matched, rules=[matrix()])
    text = " ".join(policy_points(matched[1], matched[0], result, []))
    assert "No single policy clause was found for: split, tolerance." in text


def test_points_for_accounts_payable() -> None:
    lines = invoice({"description": "Paper", "unit": "Box"}, {"description": "Pens"})
    mappings = [
        LineMapping(
            position=position,
            line_id=11,
            po_units="1.00",
            confidence=confidence,
            source="MODEL",
            problem=None if confidence else "the model is not certain",
        )
        for position, confidence in enumerate([0, 1])
    ]
    points = open_request_points(lines, ["VENDOR_INACTIVE"], mappings)
    assert points == [
        "The vendor is archived in Odoo.",
        "Line 0, 'Paper', 1.00 in unit 'Box' at 10.00: the model is not certain.",
    ]
