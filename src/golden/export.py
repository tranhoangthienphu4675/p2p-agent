"""Unpack the FATURA2 parquet files into plain images: `python -m golden.export`."""

import argparse
from pathlib import Path

import pyarrow.parquet as pq

SELLER_TAG = 6
COLUMNS = ["image", "ner_tags", "tokens", "id"]


def export(dataset_dir: Path, output_dir: Path) -> int:
    """Write `<split>/<vendor>/<id>.jpg`; `<split>/<id>` is the `source` used in the manifest."""
    paths = sorted(dataset_dir.rglob("*.parquet"))
    if not paths:
        raise FileNotFoundError(f"no parquet files under {dataset_dir}, see docs/DEVELOPMENT.md")
    count = 0
    for path in paths:
        split = path.name.partition("-")[0]
        with pq.ParquetFile(path) as file:
            for batch in file.iter_batches(batch_size=200, columns=COLUMNS):
                for row in batch.to_pylist():
                    vendor = _vendor(row["ner_tags"], row["tokens"])
                    folder = output_dir / split / vendor
                    folder.mkdir(parents=True, exist_ok=True)
                    (folder / f"{int(row['id'])}.jpg").write_bytes(row["image"]["bytes"])
                    count += 1
    return count


def _vendor(tags: list[int], tokens: list[str]) -> str:
    """The template's vendor, as a folder name; every vendor has its own template."""
    words = [token for tag, token in zip(tags, tokens, strict=True) if tag == SELLER_TAG]
    return " ".join(words).replace("/", "-") or "_no vendor name"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=Path, default=Path("data/fatura/fatura2-hf"))
    parser.add_argument("--output", type=Path, default=Path("data/fatura/images"))
    args = parser.parse_args()
    print(f"{export(args.dataset, args.output)} images in {args.output}")


if __name__ == "__main__":
    main()
