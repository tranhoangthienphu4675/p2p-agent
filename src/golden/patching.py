"""Print a case's ground truth onto its FATURA image. No AI involved: same input, same image."""

import re
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont, ImageOps

from golden.fatura import Box, Label, SourceInvoice
from golden.models import Case, Edit, InvoiceTruth, contains_value
from shared.types import format_money

FONT_DIR = Path(__file__).parent / "fonts"
PADDING = 3  # labels are a few pixels tight around the text
INK = 140  # darker pixels are text
LINE_PADDING = 2  # there is less room between the lines of one label
FIT_ERROR = 2  # pixels in width and height between a printed line and the same text in our font
BLANK = 200  # lighter pixels are background or JPEG noise (down to 208 in FATURA)
MARGIN = 5  # keep printed text this far from the right and bottom edge of the page


class PatchError(ValueError):
    """The edits do not fit the image or do not match the ground truth."""


def patch_invoice(source: SourceInvoice, case: Case) -> Image.Image:
    """Return an edited copy of the source image."""
    original = source.image
    image = original.copy()
    draw = ImageDraw.Draw(image)
    values = case.truth.printed()
    labels = [_find_label(source.labels, edit) for edit in case.edits]
    areas = [
        _padded(original, label.box) if edit.line is None else _line_area(original, label, edit)
        for edit, label in zip(case.edits, labels, strict=True)
    ]
    texts = [label.text for label in source.labels if label not in labels]

    # Erase everything first, so that a new text may use the space of an erased one.
    for edit, area in zip(case.edits, areas, strict=True):
        _erase(original, draw, edit.old_text, area)
    for edit, area in zip(case.edits, areas, strict=True):
        if edit.new_text is None:
            continue
        new_text = _fill(edit.new_text, values)
        ink = _ink_box(original, edit.old_text, area)
        _, font, left, top = _fit_font(edit.old_text, ink, edit.bold)
        _print(image, draw, new_text, (ink[0] - left, ink[1] - top), font)
        texts.append(new_text)
    for addition in case.additions:
        new_text = _fill(addition.text, values)
        font, position = _font(addition.size, addition.bold), (addition.x, addition.y)
        _print(image, draw, new_text, position, font, addition.gray)
        texts.append(new_text)

    _check_truth(texts, case.truth)
    return image


def _normalize(text: str) -> str:
    """The labels drop some punctuation: "Date: 1" on the image is "Date 1" in the label."""
    return re.sub(r"[\W_]", "", text).lower()


def _find_label(labels: list[Label], edit: Edit) -> Label:
    wanted = _normalize(edit.old_text)
    matches = [
        label
        for label in labels
        if _normalize(label.text) == wanted
        or (edit.line is not None and wanted in _normalize(label.text))
    ]
    if len(matches) != 1:
        raise PatchError(f"{edit.old_text!r} matches {len(matches)} labels, expected 1")
    return matches[0]


def _line_area(image: Image.Image, label: Label, edit: Edit) -> Box:
    """One line of a label: a row of ink between two blank rows."""
    x0, y0, x1, y1 = _padded(image, label.box)
    rows: list[list[int]] = []
    for y in range(y0, y1):
        if _find_ink(image.crop((x0, y, x1, y + 1))) is None:
            continue
        if rows and rows[-1][1] == y:
            rows[-1][1] = y + 1
        else:
            rows.append([y, y + 1])
    if edit.line is None or edit.line > len(rows):
        raise PatchError(f"{edit.old_text!r}: the label has {len(rows)} lines")
    top, bottom = rows[edit.line - 1]
    ink = _ink_box(image, edit.old_text, (x0, top, x1, bottom))
    error, *_ = _fit_font(edit.old_text, ink, edit.bold)
    if error > FIT_ERROR:
        raise PatchError(f"line {edit.line} of the label is not {edit.old_text!r}")
    return x0, top - LINE_PADDING, x1, bottom + LINE_PADDING


def _fill(template: str, values: dict[str, str]) -> str:
    try:
        return template.format_map(values)
    except KeyError as error:
        raise PatchError(f"{template!r}: the ground truth has no value for {error}") from error


def _padded(image: Image.Image, box: Box) -> Box:
    left, top = max(box[0] - PADDING, 0), max(box[1] - PADDING, 0)
    return left, top, min(box[2] + PADDING, image.width), min(box[3] + PADDING, image.height)


def _is_blank(image: Image.Image, box: Box) -> bool:
    low, _ = image.crop(box).convert("L").getextrema()
    return isinstance(low, int) and low >= BLANK


def _erase(original: Image.Image, draw: ImageDraw.ImageDraw, text: str, area: Box) -> None:
    x0, y0, x1, y1 = area
    # A side on the page edge has no neighbour to cut into.
    border = [
        side
        for side, on_edge in [
            ((x0, y0, x1, y0 + 1), y0 == 0),
            ((x0, y1 - 1, x1, y1), y1 == original.height),
            ((x0, y0, x0 + 1, y1), x0 == 0),
            ((x1 - 1, y0, x1, y1), x1 == original.width),
        ]
        if not on_edge
    ]
    if not all(_is_blank(original, side) for side in border):
        raise PatchError(f"erasing {text!r} would cut into something next to it")
    draw.rectangle((x0, y0, x1 - 1, y1 - 1), fill="white")


def _find_ink(image: Image.Image) -> Box | None:
    gray = ImageOps.grayscale(image)
    return gray.point([255 if level < INK else 0 for level in range(256)]).getbbox()


def _ink_box(image: Image.Image, text: str, area: Box) -> Box:
    x0, y0, _, _ = area
    ink = _find_ink(image.crop(area))
    if ink is None:
        raise PatchError(f"no text found on the image for {text!r}")
    return x0 + ink[0], y0 + ink[1], x0 + ink[2], y0 + ink[3]


def _font(size: float, bold: bool) -> ImageFont.FreeTypeFont:
    name = "LiberationSans-Bold.ttf" if bold else "LiberationSans-Regular.ttf"
    return ImageFont.truetype(FONT_DIR / name, size, layout_engine=ImageFont.Layout.BASIC)


def _fit_font(text: str, target: Box, bold: bool) -> tuple[int, ImageFont.FreeTypeFont, int, int]:
    """The font at which `text` best fills the target box, its error, and where its ink starts."""
    width, height = target[2] - target[0], target[3] - target[1]
    best: tuple[int, ImageFont.FreeTypeFont, int, int] | None = None
    for quarters in range(24, 121):  # 6 to 30 points
        font = _font(quarters / 4, bold)
        sample = Image.new("L", (int(font.getlength(text)) + 20, 60), "white")
        ImageDraw.Draw(sample).text((10, 10), text, font=font, fill="black")
        ink = _find_ink(sample)
        if ink is None:
            continue
        error = abs(ink[2] - ink[0] - width) + abs(ink[3] - ink[1] - height)
        if best is None or error < best[0]:
            best = error, font, ink[0] - 10, ink[1] - 10
    if best is None:
        raise PatchError(f"{text!r} has no visible characters")
    return best


def _print(
    image: Image.Image,
    draw: ImageDraw.ImageDraw,
    text: str,
    position: tuple[float, float],
    font: ImageFont.FreeTypeFont,
    gray: int = 0,
) -> None:
    x0, y0, x1, y1 = draw.textbbox(position, text, font=font)
    box = int(x0) - 1, int(y0) - 1, int(x1) + 2, int(y1) + 2
    right, bottom = image.width - MARGIN, image.height - MARGIN
    # On the left and at the top, a replaced text starts where the old one did.
    if min(box[:2]) < 0 or box[2] > right or box[3] > bottom:
        raise PatchError(f"{text!r} does not fit on the page")
    if not _is_blank(image, box):
        raise PatchError(f"{text!r} would overlap something on the image")
    draw.text(position, text, font=font, fill=(gray, gray, gray))


def _check_truth(texts: list[str], truth: InvoiceTruth) -> None:
    """Every header value must be on the finished image, and the sub-total must match the lines."""
    for name, value in truth.printed().items():
        if not any(contains_value(text, value) for text in texts):
            raise PatchError(f"{name} {value!r} is not on the finished image")
    sub_total = format_money(truth.sub_total())
    for text in texts:
        if _normalize(text).startswith("subtotal") and not contains_value(text, sub_total):
            raise PatchError(f"{text!r} does not match the line total {sub_total}")
