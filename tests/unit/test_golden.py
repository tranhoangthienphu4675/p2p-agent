import io
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from PIL import Image, ImageChops, ImageDraw
from pydantic import ValidationError

from golden.export import export
from golden.fatura import Label, SourceInvoice, group_labels, load_invoice
from golden.models import Case, Manifest, contains_value
from golden.patching import PatchError, _font, patch_invoice

DATE_BOX = (300, 30, 400, 42)
TOTAL_BOX = (50, 200, 180, 212)
TAX_BOX = (50, 170, 180, 182)


def make_source() -> SourceInvoice:
    """A small invoice in the FATURA style."""
    image = Image.new("RGB", (450, 300), "white")
    draw = ImageDraw.Draw(image)
    labels = []
    for box, printed, label in [
        ((50, 30, 140, 42), "Acme Ltd", "Acme Ltd"),
        ((50, 60, 140, 72), "INVOICE ID A-1", "INVOICE ID A-1"),
        (DATE_BOX, "Date: 18-Jan-1999", "Date 18-Jan-1999"),
        ((50, 140, 180, 152), "SUB_TOTAL : 30.00 USD", "SUB_TOTAL 30.00 USD"),
        (TAX_BOX, "TAX:VAT (3%): 0.90 USD", "TAX VAT (3%) 0.90 USD"),
        (TOTAL_BOX, "TOTAL : 31.37 USD", "TOTAL 31.37 USD"),
    ]:
        draw.text(box[:2], printed, font=_font(11, False), fill="black")
        labels.append(Label(box, label))
    return SourceInvoice(image, labels)


def make_case(**changes: Any) -> Case:
    data: dict[str, Any] = {
        "case_id": "case-001",
        "source": "train/1",
        "scenario": "S1",
        "decision": "AUTO_APPROVED",
        "odoo": {"vendor_bank_accounts": ["111"]},
        "truth": {
            "vendor_name": "Acme Ltd",
            "invoice_number": "A-1",
            "invoice_date": "2026-01-18",
            "po_number": None,
            "bank_account": None,
            "currency": "USD",
            "lines": [
                {"description": "Pen", "qty": "2.00", "unit_price": "15.00", "amount": "30.00"}
            ],
            "total_amount": "30.00",
        },
        "edits": [
            {"old_text": "Date: 18-Jan-1999", "new_text": "Date: {invoice_date}", "bold": False},
            {"old_text": "TAX:VAT (3%): 0.90 USD", "new_text": None, "bold": False},
            {
                "old_text": "TOTAL : 31.37 USD",
                "new_text": "TOTAL : {total_amount} USD",
                "bold": False,
            },
        ],
    }
    truth = data["truth"] | changes.pop("truth", {})
    return Case.model_validate(data | changes | {"truth": truth})


def with_po(**addition: Any) -> Case:
    text = {"text": "PO Number: {po_number}", "x": 300, "y": 60, "size": 11, "bold": True}
    return make_case(truth={"po_number": "PO-7"}, additions=[text | addition])


def test_patch_changes_only_the_edited_areas_and_keeps_the_source() -> None:
    source = make_source()
    untouched = source.image.copy()
    patched = patch_invoice(source, make_case())

    assert ImageChops.difference(source.image, untouched).getbbox() is None
    difference = ImageChops.difference(source.image, patched)
    for box in (DATE_BOX, TAX_BOX, TOTAL_BOX):
        area = (box[0] - 4, box[1] - 4, box[2] + 4, box[3] + 4)
        assert difference.crop(area).getbbox() is not None
        difference.paste((0, 0, 0), area)
    assert difference.getbbox() is None


def test_erased_text_leaves_a_blank_area() -> None:
    patched = patch_invoice(make_source(), make_case())
    assert patched.crop(TAX_BOX).getcolors() == [(130 * 12, (255, 255, 255))]


def test_replacement_keeps_position_and_size() -> None:
    """Printing the old value again must reproduce the source image."""
    source = make_source()
    case = make_case(truth={"invoice_date": "1999-01-18"})
    difference = ImageChops.difference(source.image, patch_invoice(source, case))
    assert difference.crop((290, 20, 410, 50)).getbbox() is None


def test_erases_a_label_at_the_page_edge() -> None:
    source = make_source()
    source.labels.append(Label((0, 250, 110, 262), "Total in words one"))
    ImageDraw.Draw(source.image).text((0, 250), "Total in words one", font=_font(11, False), fill=0)
    edits = [
        *make_case().edits,
        {"old_text": "Total in words one", "new_text": None, "bold": False},
    ]
    patched = patch_invoice(source, make_case(edits=edits))
    assert patched.crop((0, 250, 110, 262)).getcolors() == [(110 * 12, (255, 255, 255))]


def test_patch_is_deterministic() -> None:
    first, second = (patch_invoice(make_source(), make_case()) for _ in range(2))
    assert first.tobytes() == second.tobytes()


def test_addition_prints_a_new_field() -> None:
    patched = patch_invoice(make_source(), with_po())
    assert patched.crop((300, 60, 400, 75)).convert("L").getextrema()[0] < 140


@pytest.mark.parametrize(
    ("case", "message"),
    [
        (with_po(x=60, y=60), "overlap"),
        (with_po(x=400), "does not fit"),
        (with_po(text="PO Number: 7"), "po_number 'PO-7' is not on"),
        (make_case(additions=with_po().additions), "no value for 'po_number'"),
        (make_case(edits=[]), "invoice_date"),
        (make_case(truth={"vendor_name": "Other Ltd"}), "vendor_name"),
        (make_case(truth={"bank_account": "999"}), "bank_account"),
        (make_case(edits=[{"old_text": "Date: 1-Jan-1999", "new_text": None, "bold": False}]),
         "matches 0 labels"),
    ],
)  # fmt: skip
def test_patch_refuses_bad_edits(case: Case, message: str) -> None:
    with pytest.raises(PatchError, match=message):
        patch_invoice(make_source(), case)


def test_patch_refuses_lines_that_differ_from_the_printed_sub_total() -> None:
    line = {"description": "Pen", "qty": "1.00", "unit_price": "15.00", "amount": "15.00"}
    case = make_case(truth={"lines": [line], "total_amount": "15.00"})
    with pytest.raises(PatchError, match="does not match the line total"):
        patch_invoice(make_source(), case)


def test_patch_refuses_to_cut_into_a_neighbour() -> None:
    source = make_source()
    ImageDraw.Draw(source.image).line((0, 184, 449, 184), fill="black")
    with pytest.raises(PatchError, match="cut into"):
        patch_invoice(source, make_case())


@pytest.mark.parametrize(
    "truth",
    [
        {"total_amount": "30.01"},
        {"lines": [{"description": "Pen", "qty": "2", "unit_price": "15", "amount": "31"}]},
        {"lines": []},
    ],
)
def test_truth_rejects_wrong_arithmetic(truth: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        make_case(truth=truth)


@pytest.mark.parametrize(
    "changes",
    [
        {"decision": "PENDING_APPROVAL"},
        {"hitl_reason": "VARIANCE_APPROVAL"},
        {"odoo": {"vendor_bank_accounts": ["111"], "po_lines": []}},
        {"odoo": {"vendor_bank_accounts": ["111"], "receipts": [["1.00", "1.00"]]}},
    ],
)
def test_case_rejects_inconsistent_expectations(changes: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        make_case(**changes)


def test_manifest_rejects_reused_cases() -> None:
    with pytest.raises(ValidationError, match="must be unique"):
        Manifest(cases=[make_case(), make_case(case_id="case-002")])


@pytest.mark.parametrize(
    ("text", "value", "expected"),
    [
        ("TOTAL 677.45 USD", "677.45", True),
        ("PO Number :PO-1", "PO-1", True),
        ("Pay 677.45.", "677.45", True),
        ("TOTAL 1677.45", "677.45", False),
        ("TOTAL 1,677.45", "677.45", False),
        ("PO-10", "PO-1", False),
    ],
)
def test_contains_value(text: str, value: str, expected: bool) -> None:
    assert contains_value(text, value) is expected


def test_group_labels_splits_fields_by_tag_and_box() -> None:
    a, b = [0, 0, 5, 5], [0, 9, 5, 14]
    labels = group_labels([3, 3, 3, 4], [a, a, b, b], ["Date", "1", "Date", "2"])
    assert [label.text for label in labels] == ["Date 1", "Date", "2"]


def write_dataset(folder: Path) -> None:
    rows = []
    for invoice_id, color in (("1", "red"), ("0", "blue")):
        buffer = io.BytesIO()
        Image.new("RGB", (4, 4), color).save(buffer, "PNG")
        rows.append(
            {
                "image": {"bytes": buffer.getvalue(), "path": None},
                "ner_tags": [6],
                "bboxes": [[0, 0, 4, 4]],
                "tokens": [color],
                "id": invoice_id,
            }
        )
    pq.write_table(pa.Table.from_pylist(rows), folder / "train-0.parquet", row_group_size=1)


def test_export_writes_one_image_per_invoice(tmp_path: Path) -> None:
    write_dataset(tmp_path)
    assert export(tmp_path, tmp_path / "out") == 2
    with Image.open(tmp_path / "out/train/blue/0.jpg") as image:
        assert image.getpixel((0, 0)) == (0, 0, 255)


def test_load_invoice_uses_the_id_column(tmp_path: Path) -> None:
    write_dataset(tmp_path)
    invoice = load_invoice(tmp_path, "train/0")
    assert invoice.labels == [Label((0, 0, 4, 4), "blue")]
    assert invoice.image.getpixel((0, 0)) == (0, 0, 255)
    with pytest.raises(LookupError):
        load_invoice(tmp_path, "train/9")
    with pytest.raises(FileNotFoundError):
        load_invoice(tmp_path, "test/0")
