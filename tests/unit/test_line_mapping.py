"""The mapping of invoice lines to order lines, with prepared answers instead of a real model."""

import json
from decimal import Decimal
from typing import Any

import pytest

from agent.extractor import (
    ExtractedLine,
    InvoiceSchema,
    LineCorrection,
    LineMapping,
    confirm_lines,
    map_lines,
    mapped_lines,
)
from agent.matching import match_invoice
from agent.providers import FakeModelProvider, InvalidOutput
from mcp_odoo_server.schemas import GoodsReceipts, PurchaseOrder, PurchaseOrderLine


def invoice(*lines: dict[str, Any], notes: tuple[str, ...] = ()) -> InvoiceSchema:
    defaults = {"sku": None, "unit": None, "qty": "1.00", "unit_price": "10.00"}
    return InvoiceSchema(
        vendor_name="Vendor",
        invoice_number="INV-1",
        invoice_date="2026-02-17",
        po_number="PO-1",
        currency="USD",
        lines=[ExtractedLine.model_validate(defaults | line) for line in lines],
        charges=[],
        total_amount="10.00",
        bank_account=None,
        notes=list(notes),
        announces_bank_change=False,
        steers_processing=False,
    )


def order(*lines: dict[str, Any]) -> PurchaseOrder:
    defaults = {"sku": None, "uom": "Units", "qty_ordered": "100.00", "qty_invoiced": "0.00"}
    defaults |= {"unit_price": "10.00"}
    return PurchaseOrder(
        po_id=1,
        po_number="PO-1",
        vendor_id=1,
        state="purchase",
        department="FIN",
        is_urgent=False,
        currency="USD",
        lines=[
            PurchaseOrderLine.model_validate(defaults | {"line_id": 11 + index} | line)
            for index, line in enumerate(lines)
        ],
    )


def reply(*lines: dict[str, Any]) -> str:
    defaults = {"position": 0, "line_id": 11, "confidence": 0.95}
    defaults |= {"pieces_per_invoice_unit": 1, "pieces_per_order_unit": 1}
    return json.dumps({"lines": [defaults | line for line in lines]})


PAPER = {"description": "Copy paper A4"}
PAPER_ORDER = {"name": "A4 printer paper, white"}


def map_one(answer: str, line: dict[str, Any], *order_lines: dict[str, Any]) -> LineMapping:
    (mapping,) = map_lines(FakeModelProvider([answer]), invoice(line), order(*order_lines))
    return mapping


# --- Without the model ---


@pytest.mark.parametrize(
    "line",
    [
        {"description": "  character FEEL right"},
        {"sku": "867746", "description": "Something else"},
        {"description": "Character feel right.", "unit": "pcs"},
        {"sku": "V-1", "description": "Character feel right."},  # the vendor's own code
    ],
)
def test_the_same_item_needs_no_model(line: dict[str, Any]) -> None:
    provider = FakeModelProvider([])
    purchase = order({"sku": "867746", "name": "Character feel right."}, {"name": "Add."})
    (mapping,) = map_lines(provider, invoice(line), purchase)
    assert (mapping.line_id, mapping.po_units, mapping.source) == (11, 1, "EXACT")
    assert mapping.confirmed
    assert provider.calls == []


@pytest.mark.parametrize(
    ("line", "order_lines"),
    [
        ({"description": "Paper"}, [{"name": "Paper"}, {"name": "Paper"}]),
        (
            {"sku": "A1", "description": "Pen"},
            [{"sku": "A1", "name": "Paper"}, {"sku": "B1", "name": "Pen"}],
        ),
    ],
    ids=["same description twice", "code and description disagree"],
)
def test_several_fitting_order_lines_need_a_human(
    line: dict[str, Any], order_lines: list[dict[str, Any]]
) -> None:
    provider = FakeModelProvider([])
    (mapping,) = map_lines(provider, invoice(line), order(*order_lines))
    assert not mapping.confirmed
    assert mapping.problem == "several order lines fit"
    assert provider.calls == []


def test_the_code_decides_between_equal_descriptions() -> None:
    purchase = order({"sku": "A1", "name": "Paper"}, {"sku": "B1", "name": "Paper"})
    line = {"sku": "b1", "description": "Paper"}
    (mapping,) = map_lines(FakeModelProvider([]), invoice(line), purchase)
    assert (mapping.line_id, mapping.confirmed) == (12, True)


def test_another_size_is_not_the_same_item() -> None:
    provider = FakeModelProvider([reply({"line_id": None, "confidence": 0.9})])
    line = {"description": "Cleaner 1.5 l"}
    (mapping,) = map_lines(provider, invoice(line), order({"name": "Cleaner 15 l"}))
    assert len(provider.calls) == 1  # code did not take it for the same item
    assert not mapping.confirmed


# --- With the model ---


def test_the_model_gets_only_the_open_lines_and_no_prices() -> None:
    provider = FakeModelProvider([reply({"position": 1, "line_id": 12})])
    lines = invoice({"description": "Pen"}, PAPER, notes=("Thank you!",))
    mappings = map_lines(provider, lines, order({"name": "Pen"}, PAPER_ORDER))

    assert [(m.position, m.line_id, m.source) for m in mappings] == [
        (0, 11, "EXACT"),
        (1, 12, "MODEL"),
    ]
    (request,) = provider.requests
    assert request.data == {
        "invoice_lines": [
            {"position": 1, "sku": None, "description": "Copy paper A4", "unit": None}
        ],
        "invoice_notes": [],
        "order_lines": [
            {"line_id": 11, "sku": None, "name": "Pen", "uom": "Units"},
            {"line_id": 12, "sku": None, "name": "A4 printer paper, white", "uom": "Units"},
        ],
    }


@pytest.mark.parametrize(("confidence", "confirmed"), [(0.85, True), (0.84, False)])
def test_low_confidence_needs_a_human(confidence: float, confirmed: bool) -> None:
    mapping = map_one(reply({"confidence": confidence}), PAPER, PAPER_ORDER)
    assert mapping.line_id == 11  # stays as a suggestion
    assert mapping.confirmed is confirmed


@pytest.mark.parametrize(
    ("answer", "problem"),
    [
        (reply({"line_id": None}), "found no order line"),
        (reply({"line_id": 99}), "not on the order"),
        (reply({"position": 5}), "found no order line"),
        (reply({}, {}), "found no order line"),
        (reply(), "found no order line"),
        (reply({"pieces_per_invoice_unit": 5}), "packages of 5"),
        (reply({"pieces_per_order_unit": 5}), "packages of 5"),
    ],
)
def test_a_confident_model_is_refused_without_evidence(answer: str, problem: str) -> None:
    mapping = map_one(answer, PAPER, PAPER_ORDER)
    assert not mapping.confirmed
    assert mapping.problem is not None and problem in mapping.problem


def test_the_model_cannot_move_a_line_that_code_recognised() -> None:
    line = {"description": "Pen", "unit": "Box of 10"}
    answer = reply({"line_id": 12, "pieces_per_invoice_unit": 10})
    assert not map_one(answer, line, {"name": "Pen"}, {"name": "Gold pen"}).confirmed


@pytest.mark.parametrize(
    ("description", "name", "confirmed"),
    [
        ("Hex bolt M10 x 40 mm", "Hex bolt M8 x 40 mm", False),
        ("Cleaner 1.5 l bottle", "Cleaner, bottle of 15 l", False),
        ("Bolt hex. M8x40 SS", "Hex bolt M8 x 40 mm, stainless steel", True),
        ("A4 paper 80gsm", "Paper A4 80 g/m2", True),
        ("Hex bolt M8", "Hex bolt M8 x 40 mm", True),  # nothing contradicts, the model decides
    ],
)
def test_different_sizes_are_never_the_same_item(
    description: str, name: str, confirmed: bool
) -> None:
    answer = reply({"confidence": 0.95})
    assert map_one(answer, {"description": description}, {"name": name}).confirmed is confirmed


def test_the_package_size_is_no_different_size() -> None:
    answer = reply({"pieces_per_invoice_unit": 25})
    line = {"description": "Bolt M8x40, pack of 25"}
    mapping = map_one(answer, line, {"name": "Hex bolt M8 x 40 mm, A2"})
    assert (mapping.confirmed, mapping.po_units) == (True, 25)


# --- Units ---


@pytest.mark.parametrize(
    ("unit", "uom", "pieces", "po_units"),
    [
        ("Box of 10", "Units", (10, 1), "10"),
        ("Dozen", "Units", (12, 1), "12"),
        ("Each", "Box of 10", (1, 10), "0.1"),
        ("Case of 24", "6-pack", (24, 6), "4"),
    ],
)
def test_units_are_converted_by_code(
    unit: str, uom: str, pieces: tuple[int, int], po_units: str
) -> None:
    answer = reply({"pieces_per_invoice_unit": pieces[0], "pieces_per_order_unit": pieces[1]})
    mapping = map_one(answer, {"description": "Pen", "unit": unit}, {"name": "Pen", "uom": uom})
    assert mapping.confirmed
    assert mapping.po_units == Decimal(po_units)


def test_a_factor_that_would_be_rounded_needs_a_human() -> None:
    answer = reply({"pieces_per_order_unit": 3})
    line = {"description": "Pen", "unit": "each"}
    mapping = map_one(answer, line, {"name": "Pen", "uom": "Pack of 3"})
    assert not mapping.confirmed
    assert mapping.line_id == 11


def test_a_part_of_another_number_is_no_evidence() -> None:
    answer = reply({"pieces_per_invoice_unit": 5})
    line = {"description": "Rope 2.5 m, bag of 15"}
    assert not map_one(answer, line, {"name": "Rope"}).confirmed


def test_only_notes_about_packages_are_evidence() -> None:
    answer = reply({"pieces_per_invoice_unit": 8})
    notes = ("Please send payment within 8 days.",)
    (mapping,) = map_lines(
        FakeModelProvider([answer]), invoice(PAPER, notes=notes), order(PAPER_ORDER)
    )
    assert not mapping.confirmed


def test_boxes_from_a_note_match_the_order_to_the_cent() -> None:
    """case-003: the invoice counts boxes, the order counts units."""
    lines = invoice(
        {"description": "Character feel right.", "qty": "1.00", "unit_price": "36.95"},
        {"description": "Add.", "qty": "4.00", "unit_price": "56.10"},
        notes=("Note: quantities are in boxes of 5 units.",),
    ).model_copy(update={"total_amount": Decimal("261.35")})
    purchase = order(
        {"sku": "A", "name": "Character feel right.", "unit_price": "7.39"},
        {"sku": "B", "name": "Add.", "unit_price": "11.22"},
    )
    boxes = {"pieces_per_invoice_unit": 5}
    provider = FakeModelProvider([reply(boxes, boxes | {"position": 1, "line_id": 12})])
    items = [
        {"sku": "A", "uom": "Units", "qty_received": "5.00"},
        {"sku": "B", "uom": "Units", "qty_received": "20.00"},
    ]
    receipt = {"grn_name": "GRN", "state": "done", "date_done": "2026-02-10", "items": items}

    result = match_invoice(
        lines.header(),
        mapped_lines(lines, map_lines(provider, lines, purchase)),
        [],
        purchase,
        GoodsReceipts.model_validate({"po_number": "PO-1", "receipts": [receipt]}),
        [],
        [],
    )
    assert (result.total_variance, result.overbilled, result.total_matches) == (0, [], True)


def test_open_lines_never_reach_the_matching_engine() -> None:
    lines = invoice(PAPER)
    mappings = map_lines(FakeModelProvider([reply({"confidence": 0.5})]), lines, order(PAPER_ORDER))
    with pytest.raises(ValueError, match="line 1 has no confirmed"):
        mapped_lines(lines, mappings)


def test_a_wrong_answer_is_corrected_with_the_original_input() -> None:
    provider = FakeModelProvider(["{}", reply({})])
    (mapping,) = map_lines(provider, invoice(PAPER), order(PAPER_ORDER))
    assert mapping.confirmed
    first, second = provider.requests
    assert first.data is not None and second.data is not None
    assert second.data["order_lines"] == first.data["order_lines"]
    assert second.data["previous_answer"] == "{}"


def test_confidence_above_one_is_refused() -> None:
    provider = FakeModelProvider([reply({"confidence": 95})] * 3)
    with pytest.raises(InvalidOutput):
        map_lines(provider, invoice(PAPER), order(PAPER_ORDER))


# --- Answers of a human ---


def two_lines() -> tuple[list[LineMapping], PurchaseOrder]:
    """Line 0 is recognised by its code, line 1 is still open."""
    lines = invoice({"sku": "A", "description": "Paper"}, {"description": "Thing"})
    purchase = order({"sku": "A", "name": "Paper"}, {"sku": "B", "name": "Pens"})
    answer = reply({"position": 1, "line_id": None})
    return map_lines(FakeModelProvider([answer]), lines, purchase), purchase


def correct(position: int, line_id: int, po_units: str = "1.00") -> LineCorrection:
    return LineCorrection.model_validate(
        {"position": position, "line_id": line_id, "po_units": po_units}
    )


def test_a_human_completes_the_mapping() -> None:
    mappings, purchase = two_lines()
    first, second = confirm_lines(mappings, [correct(1, 12, "10.00")], purchase)
    assert first == mappings[0]
    assert (second.line_id, second.po_units, second.source) == (12, 10, "HUMAN")
    assert second.confirmed


def test_a_human_corrects_a_confirmed_line() -> None:
    mappings, purchase = two_lines()
    first, _ = confirm_lines(mappings, [correct(0, 12), correct(1, 11)], purchase)
    assert (first.line_id, first.source) == (12, "HUMAN")


@pytest.mark.parametrize(
    ("corrections", "problem"),
    [
        ([], "line 1 needs"),
        ([correct(0, 11)], "line 1 needs"),
        ([correct(1, 99)], "not on order PO-1"),
        ([correct(1, 12), correct(2, 12)], r"no lines \[2\]"),
        ([correct(1, 12), correct(1, 11)], "given twice"),
    ],
)
def test_incomplete_answers(corrections: list[LineCorrection], problem: str) -> None:
    mappings, purchase = two_lines()
    with pytest.raises(ValueError, match=problem):
        confirm_lines(mappings, corrections, purchase)
