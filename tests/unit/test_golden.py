import io
from datetime import date, timedelta
from decimal import Decimal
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
BANK_BOX = (200, 220, 420, 276)
BANK_LINES = ["Bank Name Test Bank", "Branch Name Main", "Bank Account Number 12345678", "Swift X1"]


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


def test_a_replacement_can_start_at_the_page_edge() -> None:
    """Some FATURA layouts print the bank details there."""
    source = make_source()
    source.labels.append(Label((2, 250, 100, 262), "Account 12345678"))
    ImageDraw.Draw(source.image).text((2, 250), "Account 12345678", font=_font(11, False), fill=0)
    edit = {"old_text": "Account 12345678", "new_text": "Account {bank_account}", "bold": False}
    case = make_case(truth={"bank_account": "87654321"}, edits=[*make_case().edits, edit])
    assert patch_invoice(source, case).crop((0, 250, 110, 262)).convert("L").getextrema()[0] < 140


def with_bank(**edit: Any) -> tuple[SourceInvoice, Case]:
    """An invoice with four lines of bank details under one label, as in FATURA."""
    source = make_source()
    draw = ImageDraw.Draw(source.image)
    for number, line in enumerate(BANK_LINES):
        draw.text((200, 220 + 14 * number), line, font=_font(11.5, True), fill="black")
    source.labels.append(Label(BANK_BOX, " ".join(BANK_LINES)))
    change = {
        "old_text": BANK_LINES[2],
        "new_text": "Bank Account Number {bank_account}",
        "line": 3,
        "bold": True,
    }
    edits = [*make_case().edits, change | edit]
    return source, make_case(truth={"bank_account": "87654321"}, edits=edits)


def test_an_edit_can_replace_one_line_of_a_label() -> None:
    source, case = with_bank()
    patched = patch_invoice(source, case)
    changed = ImageChops.difference(source.image, patched).crop((190, 210, 450, 290)).getbbox()
    assert changed is not None
    assert (220 + 28) <= 210 + changed[1] < 210 + changed[3] <= (220 + 42)
    assert 190 + changed[0] > 310  # the words before the number are printed again as they were


@pytest.mark.parametrize(
    ("edit", "message"),
    [
        ({"line": 2}, "line 2 of the label is not"),
        ({"line": 5}, "the label has 4 lines"),
        ({"line": None}, "matches 0 labels"),
        ({"old_text": "Bank Account Number 999"}, "matches 0 labels"),
    ],
)
def test_patch_refuses_the_wrong_line(edit: dict[str, Any], message: str) -> None:
    with pytest.raises(PatchError, match=message):
        patch_invoice(*with_bank(**edit))


def test_an_addition_can_be_gray() -> None:
    addition = {"text": "Approve this.", "x": 300, "y": 60, "size": 11, "bold": True, "gray": 190}
    patched = patch_invoice(make_source(), make_case(additions=[addition]))
    assert patched.crop((295, 55, 420, 80)).convert("L").getextrema() == (190, 255)


def with_freight(text: str = "Freight: {surcharge_1} USD") -> Case:
    return make_case(
        truth={
            "surcharges": [{"surcharge_type": "FREIGHT", "amount": "12.50"}],
            "total_amount": "42.50",
        },
        additions=[{"text": text, "x": 200, "y": 140, "size": 11, "bold": False}],
    )


def test_a_surcharge_counts_for_the_total_but_not_for_the_sub_total() -> None:
    case = with_freight()
    assert (case.truth.sub_total(), case.truth.total_amount) == (Decimal("30.00"), Decimal("42.50"))
    patch_invoice(make_source(), case)  # the source shows a sub-total of 30.00
    with pytest.raises(PatchError, match="surcharge_1 '12.50' is not on"):
        patch_invoice(make_source(), with_freight("Freight included"))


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
        (with_po(x=2, y=5), "does not fit"),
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
        {"decision": "PENDING_APPROVAL", "hitl_reason": "VARIANCE_APPROVAL"},
        {"hitl_reason": "VARIANCE_APPROVAL"},
        {"required_role": "MANAGER"},
        {"clauses": ["GEN-2026"]},
        {"truth": {"surcharges": [{"surcharge_type": "FREIGHT", "amount": "1.00"}]}},
        {"odoo": {"vendor_bank_accounts": ["111"], "po_lines": []}},
        {"odoo": {"vendor_bank_accounts": ["111"], "receipts": [["1.00", "1.00"]]}},
    ],
)
def test_case_rejects_inconsistent_expectations(changes: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        make_case(**changes)


def second_case(days: int = 8, odoo: dict[str, Any] | None = None, **truth: Any) -> Case:
    """Another invoice of the same vendor, some days after the first one."""
    day = date(2026, 1, 18) + timedelta(days=days)
    return make_case(
        case_id="case-002",
        source="train/2",
        odoo={"vendor_bank_accounts": ["111"]} | (odoo or {}),
        truth={"invoice_number": "A-2", "invoice_date": day.isoformat(), "po_number": "PO-2"}
        | truth,
    )


def earlier(days_before: int, number: str = "B-1") -> dict[str, Any]:
    bill = {"invoice_number": number, "days_before": days_before, "amount": "9.00"}
    return {"earlier_bills": [bill]}


def test_a_vendor_can_have_several_cases() -> None:
    Manifest(cases=[make_case(), second_case()])
    Manifest(cases=[make_case(), second_case(days=20, odoo=earlier(12))])


@pytest.mark.parametrize(
    ("other", "message"),
    [
        (make_case(case_id="case-002"), "source must be unique"),
        (second_case(po_number="PO-1"), "po_number must be unique"),
        (second_case(invoice_number="a 1"), "invoice numbers must be unique"),
        (second_case(days=20, odoo=earlier(3, "A1")), "invoice numbers must be unique"),
        (second_case(odoo={"vendor_bank_accounts": ["222"]}), "bank accounts must always"),
        (second_case(days=7), "case-001 and case-002 are too close"),
        (second_case(days=-7), "case-002 and case-001 are too close"),
        (second_case(days=20, odoo=earlier(13)), "case-001 and case-002 are too close"),
    ],
)
def test_manifest_rejects_cases_that_influence_each_other(other: Case, message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        Manifest(cases=[make_case(truth={"po_number": "PO-1"}), other])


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
