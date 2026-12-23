"""Build the golden invoice images: `python -m golden.build`."""

import argparse
from pathlib import Path

from PIL import Image

from golden.fatura import load_invoice
from golden.models import Manifest
from golden.patching import patch_invoice


def build(manifest_path: Path, dataset_dir: Path, image_dir: Path, review_dir: Path) -> int:
    """Write one image per case, plus a before/after sheet for the visual review."""
    manifest = Manifest.model_validate_json(manifest_path.read_text(encoding="utf-8"))
    image_dir.mkdir(parents=True, exist_ok=True)
    review_dir.mkdir(parents=True, exist_ok=True)
    for case in manifest.cases:
        source = load_invoice(dataset_dir, case.source)
        patched = patch_invoice(source, case)
        patched.save(image_dir / f"{case.case_id}.jpg", quality=95, subsampling=0)
        _side_by_side(source.image, patched).save(review_dir / f"{case.case_id}.png")
        print(f"{case.case_id}: built from {case.source}")
    return len(manifest.cases)


def _side_by_side(before: Image.Image, after: Image.Image) -> Image.Image:
    gap = 8
    size = before.width + gap + after.width, max(before.height, after.height)
    sheet = Image.new("RGB", size, "red")
    sheet.paste(before, (0, 0))
    sheet.paste(after, (before.width + gap, 0))
    return sheet


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, default=Path("data/golden/manifest.json"))
    parser.add_argument("--dataset", type=Path, default=Path("data/fatura/fatura2-hf"))
    parser.add_argument("--images", type=Path, default=Path("data/golden/images"))
    parser.add_argument("--review", type=Path, default=Path("data/golden/review"))
    args = parser.parse_args()
    count = build(args.manifest, args.dataset, args.images, args.review)
    print(f"{count} images in {args.images}, before/after sheets in {args.review}")


if __name__ == "__main__":
    main()
