"""Read single invoices from the FATURA2 parquet files."""

import io
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

import pyarrow.compute as pc
import pyarrow.parquet as pq
from PIL import Image

Box = tuple[int, int, int, int]


@dataclass(frozen=True)
class Label:
    box: Box
    text: str


@dataclass(frozen=True)
class SourceInvoice:
    image: Image.Image
    labels: list[Label]


def group_labels(
    tags: Sequence[int], boxes: Sequence[Sequence[int]], tokens: Sequence[str]
) -> list[Label]:
    """Join the tokens of one field: they are consecutive and share a tag and a box."""
    fields: list[tuple[int, Box, list[str]]] = []
    for tag, (x0, y0, x1, y1), token in zip(tags, boxes, tokens, strict=True):
        box = (x0, y0, x1, y1)
        if fields and fields[-1][:2] == (tag, box):
            fields[-1][2].append(token)
        else:
            fields.append((tag, box, [token]))
    return [Label(box, " ".join(words)) for _, box, words in fields]


def load_invoice(dataset_dir: Path, source: str) -> SourceInvoice:
    """Load `train/3507`: the split and the dataset's `id` column, not the row number."""
    split, _, invoice_id = source.partition("/")
    paths = sorted(dataset_dir.rglob(f"{split}-*.parquet"))
    if not paths:
        raise FileNotFoundError(
            f"no {split}-*.parquet under {dataset_dir}, see docs/DEVELOPMENT.md"
        )
    for path in paths:
        with pq.ParquetFile(path) as file:
            for group in range(file.num_row_groups):
                ids = file.read_row_group(group, columns=["id"]).column("id")
                row = pc.index(ids, invoice_id).as_py()
                if row < 0:
                    continue
                record = file.read_row_group(group).slice(row, 1).to_pylist()[0]
                image = Image.open(io.BytesIO(record["image"]["bytes"])).convert("RGB")
                labels = group_labels(record["ner_tags"], record["bboxes"], record["tokens"])
                return SourceInvoice(image, labels)
    raise LookupError(f"{source} is not in {dataset_dir}")
