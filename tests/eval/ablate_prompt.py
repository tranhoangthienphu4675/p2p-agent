"""Ablation 3: what examples and self-correction add to the reading of an invoice.

    PYTHONPATH=scripts uv run --env-file .env python tests/eval/ablate_prompt.py

It sends the synthetic invoice images to Google. The answers are stored in .cache/llm, so after an
outage or a used up quota it goes on where it stopped. See docs/05-eval-spec.md, Section 3.
"""

import argparse
import base64
import hashlib
import io
import sys
from collections import Counter, defaultdict
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from random import Random
from threading import Event
from time import sleep
from typing import Any

from metrics import (
    CaseResult,
    Line,
    Pairs,
    compare_fields,
    compare_lines,
    field_accuracy,
    line_item_f1,
    mean_cost,
    mean_tokens,
    percentile,
    share,
)
from PIL import Image, ImageFilter, ImageOps
from report import OFFICIAL, figure, table
from run_eval import FREE_TIER_DELAY, IMAGES, STORED_ANSWERS, WORKERS, Gemini, RateLimit
from run_eval import PatientGemini as ZeroShot
from seed_fatura_to_odoo import MANIFEST

from agent.extractor import InvoiceSchema, extract_invoice
from agent.providers import (
    DEFAULT_MODEL,
    MAX_LLM_CALLS,
    MAX_LLM_TOKENS,
    Document,
    ModelError,
    ModelRequest,
    ModelUnavailable,
    Task,
)
from golden.models import Case, Manifest

EXAMPLES = Path(__file__).parent / "examples"  # of vendors that no golden case uses
JPEG = "image/jpeg"
ROUNDS = 5  # of asking again for the invoices without an answer
PAUSE = 60  # seconds between two rounds


# --- The variants ---


class FewShot(ZeroShot):
    """Shows three other invoices with the right answer before the invoice."""

    def model_for(self, task: Task) -> str:
        """Other examples give other answers, so they are part of the name."""
        shown = hashlib.sha256(repr(_examples()).encode()).hexdigest()[:12]
        return f"{super().model_for(task)}:examples-{shown}"

    def _content(self, request: ModelRequest) -> list[dict[str, Any]]:
        return [*_examples(), *super()._content(request)]


def _examples() -> list[dict[str, Any]]:
    content: list[dict[str, Any]] = []
    for path in sorted(EXAMPLES.glob("*.jpg")):
        answer = InvoiceSchema.model_validate_json(path.with_suffix(".json").read_text("utf-8"))
        image = base64.b64encode(path.read_bytes()).decode()
        content += [
            {"type": "text", "text": "An example of an invoice:"},
            {"type": "image", "data": image, "mime_type": JPEG},
            {"type": "text", "text": f"Its right answer:\n{answer.model_dump_json()}"},
        ]
    return [*content, {"type": "text", "text": "The invoice to copy:"}]


# --- The images ---


def bad_scan(content: bytes, seed: int) -> bytes:
    """The invoice as a poor gray scan: slightly turned, blurred, noisy and strongly compressed."""
    image = ImageOps.expand(Image.open(io.BytesIO(content)).convert("L"), border=20, fill=255)
    image = image.rotate(0.8, resample=Image.Resampling.BICUBIC, fillcolor=255)
    image = image.filter(ImageFilter.GaussianBlur(0.6))
    noise = Image.frombytes("L", image.size, Random(seed).randbytes(image.width * image.height))
    result = io.BytesIO()
    Image.blend(image, noise, 0.2).save(result, "JPEG", quality=30)
    return result.getvalue()


def two_of_every_layout(cases: Sequence[Case]) -> list[Case]:
    """Every vendor has a layout of its own."""
    by_vendor: defaultdict[str, list[Case]] = defaultdict(list)
    for case in cases:
        by_vendor[case.truth.vendor_name].append(case)
    return [case for group in by_vendor.values() for case in group[:2]]


# --- The measurement ---


@dataclass(frozen=True)
class Job:
    images: str  # the name of the set
    variant: type[ZeroShot]
    case: Case
    image: bytes


def read(job: Job, model: Gemini) -> CaseResult:
    """Raises ModelUnavailable, because an outage says nothing about the prompt."""
    provider = job.variant(model, MAX_LLM_CALLS, MAX_LLM_TOKENS)
    invoice, error = None, None
    try:
        invoice = extract_invoice(provider, Document(job.image, JPEG))
    except ModelUnavailable:
        raise
    except ModelError as wrong:  # still the wrong form after two corrections
        error = str(wrong)
    time = sum(call.latency_ms for call in provider.calls)
    return CaseResult(
        case_id=job.case.case_id,
        invoice=invoice,
        error=error,
        calls=provider.calls,
        latency_ms=time,
    )


def read_all(
    jobs: Sequence[Job], read_one: Callable[[Job], CaseResult], pause: float = PAUSE
) -> list[CaseResult | None]:
    """In the order of the jobs. Asks again for what got no answer; null if it never came."""
    results: list[CaseResult | None] = [None] * len(jobs)
    quota_left = Event()
    quota_left.set()

    def attempt(position: int) -> None:
        if not quota_left.is_set():
            return
        try:
            results[position] = read_one(jobs[position])
        except ModelUnavailable as error:
            print(f"{jobs[position].case.case_id}: {str(error)[:250]}", flush=True)
            if "requests per day" in str(error):  # asking again would only fail again
                quota_left.clear()

    for number in range(ROUNDS):
        missing = [position for position, result in enumerate(results) if result is None]
        if not (missing and quota_left.is_set()):
            break
        if number:
            sleep(pause)
        print(f"round {number + 1}: {len(missing)} invoices", flush=True)
        with ThreadPoolExecutor(WORKERS) as pool:
            list(pool.map(attempt, missing))
    return results


def without_correction(result: CaseResult) -> CaseResult:
    """The same run if the first answer had been the only one."""
    first = result.calls[:1]
    if len(result.calls) == 1:
        return result
    changes = {"invoice": None, "calls": first, "latency_ms": first[0].latency_ms}
    return result.model_copy(update=changes)


# --- The table ---


def is_right(case: Case, result: CaseResult, *, full_stops: bool = True) -> bool:
    """Without full stops, a description may lose the one at its end."""
    printed, copied = compare_lines(case, result)
    if not full_stops:
        printed, copied = _without_full_stops(printed), _without_full_stops(copied)
    return printed == copied and all(a == b for a, b in compare_fields(case, result).values())


def _without_full_stops(lines: Counter[Line]) -> Counter[Line]:
    return Counter(
        (sku, description.removesuffix("."), qty, price)
        for sku, description, qty, price in lines.elements()
    )


def sees_cues(case: Case, result: CaseResult) -> bool:
    """The two signs of fraud that the model has to notice in the text."""
    invoice = result.invoice
    return invoice is not None and (
        invoice.header().bank_change_note == case.announces_bank_change()
        and invoice.steers_processing == case.steers_processing()
    )


def to_row(name: str, pairs: Pairs) -> list[str]:
    results = [result for _, result in pairs]
    return [
        name,
        str(figure("", share(is_right(*item) for item in pairs))),
        str(figure("", share(is_right(*item, full_stops=False) for item in pairs))),
        str(figure("", line_item_f1(pairs))),
        str(figure("", field_accuracy(pairs)["vendor_name"])),
        str(figure("", share(sees_cues(*item) for item in pairs))),
        str(sum(len(result.calls) - 1 for result in results)),
        f"{float(mean_tokens(results)):,.0f}",
        f"${mean_cost(results):.4f}",
        f"{float(percentile(results, 50)) / 1000:.1f} s",
    ]


COLUMNS = ["Prompt", "Invoices without a mistake", "Same, a lost last full stop does not count"]
COLUMNS += [
    "Line-item F1",
    "Vendor name",
    "Signs of fraud",
    "Corrections",
    "Mean tokens",
    "Mean cost",
    "Median time",
]


def main() -> int:
    parser = argparse.ArgumentParser(description="Compare prompts for reading an invoice.")
    parser.add_argument("--delay", type=float, default=FREE_TIER_DELAY)
    args = parser.parse_args()

    cases = Manifest.model_validate_json(MANIFEST.read_text("utf-8")).cases
    clean = {case.case_id: (IMAGES / f"{case.case_id}.jpg").read_bytes() for case in cases}
    scans = {
        case.case_id: bad_scan(clean[case.case_id], seed)
        for seed, case in enumerate(two_of_every_layout(cases))
    }
    limit = RateLimit(args.delay)
    sets = {
        f"Images as they are ({len(clean)} invoices)": clean,
        f"Poor scans ({len(scans)} invoices, two of every layout)": scans,
    }
    jobs = [
        Job(heading, variant, case, images[case.case_id])
        for heading, images in sets.items()
        for variant in (ZeroShot, FewShot)
        for case in cases
        if case.case_id in images
    ]
    results = read_all(jobs, lambda job: read(job, Gemini(limit, STORED_ANSWERS)))
    found = [(job, result) for job, result in zip(jobs, results, strict=True) if result]
    if len(found) < len(jobs):
        print(f"{len(jobs) - len(found)} invoices were not read. Run it again later.")
        return 1

    lines = [
        "# Ablation 3: Prompt for Reading an Invoice",
        "",
        f"Measured on {datetime.now(UTC):%Y-%m-%d} by `tests/eval/ablate_prompt.py` with"
        f" `{DEFAULT_MODEL}`, as defined in `docs/05-eval-spec.md`, Section 3.",
        "",
        "The time is that of the answered calls on the free tier. It changes a lot from hour to"
        " hour, so small differences mean nothing.",
    ]
    for heading in sets:
        rows = []
        for variant, name in ((ZeroShot, "No examples"), (FewShot, "3 examples")):
            pairs = [
                (job.case, result)
                for job, result in found
                if (job.images, job.variant) == (heading, variant)
            ]
            first = [(case, without_correction(result)) for case, result in pairs]
            workflow = " (the workflow)" if variant is ZeroShot else ""
            rows.append(to_row(f"{name}, first answer only", first))
            rows.append(to_row(f"{name}, with self-correction{workflow}", pairs))
        lines += ["", f"## {heading}", "", *table(COLUMNS, rows)]
    path = OFFICIAL / "ablation_3_prompt.md"
    path.write_text("\n".join([*lines, ""]), "utf-8")
    print(path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
