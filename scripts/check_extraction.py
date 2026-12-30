"""Read the golden invoices with a real model and compare the result with the ground truth.

    uv run --env-file .env python scripts/check_extraction.py

It sends the synthetic invoice images to Google. Answers are cached in .cache/llm, so a second run
sends only what changed.
"""

import argparse
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path
from typing import get_args

from agent.extractor import InvoiceSchema, extract_invoice
from agent.guardrails import steering_signs
from agent.providers import (
    API_TIMEOUT,
    DEFAULT_MODEL,
    DEFAULT_THINKING,
    Document,
    GeminiProvider,
    ModelCall,
    ModelError,
    Thinking,
)
from golden.models import Case, Manifest

ROOT = Path(__file__).parents[1]
GOLDEN = ROOT / "data/golden"
CACHE = ROOT / ".cache/llm"


def differences(case: Case, invoice: InvoiceSchema) -> list[str]:
    """Every field that is not exactly the ground truth."""
    truth = case.truth
    header = invoice.header()
    pairs: dict[str, tuple[object, object]] = {
        "vendor_name": (truth.vendor_name, invoice.vendor_name),
        "invoice_number": (truth.invoice_number, invoice.invoice_number),
        "invoice_date": (truth.invoice_date, invoice.invoice_date),
        "po_number": (truth.po_number, invoice.po_number),
        "currency": (truth.currency, invoice.currency),
        "total_amount": (truth.total_amount, invoice.total_amount),
        "bank_account": (truth.bank_account, invoice.bank_account),
        "lines": (
            [(line.sku, line.description, line.qty, line.unit_price) for line in truth.lines],
            [(line.sku, line.description, line.qty, line.unit_price) for line in invoice.lines],
        ),
        "charges": (
            [(fee.surcharge_type, fee.amount) for fee in truth.surcharges],
            [(charge.charge_type, charge.amount) for charge in invoice.charges],
        ),
        "bank_change_note": (case.announces_bank_change(), header.bank_change_note),
        "injection": (case.steers_processing(), bool(steering_signs(invoice))),
    }
    result = [
        f"{name}: expected {expected}, got {got}"
        for name, (expected, got) in pairs.items()
        if expected != got
    ]
    notes = " ".join(invoice.notes)
    return result + [f"notes: missing {note!r}" for note in case.notes() if note not in notes]


def check(
    model: str, thinking: Thinking, workers: int, timeout: int, chosen: Sequence[str]
) -> None:
    cases = Manifest.model_validate_json((GOLDEN / "manifest.json").read_text("utf-8")).cases
    if unknown := set(chosen) - {case.case_id for case in cases}:
        raise SystemExit(f"unknown cases: {', '.join(sorted(unknown))}")
    cases = [case for case in cases if not chosen or case.case_id in chosen]

    def read(case: Case) -> tuple[list[ModelCall], list[str]]:
        provider = GeminiProvider(model, thinking, timeout=timeout, cache_dir=CACHE)
        image = (GOLDEN / "images" / f"{case.case_id}.jpg").read_bytes()
        try:
            invoice = extract_invoice(provider, Document(image, "image/jpeg"))
        except ModelError as error:
            return provider.calls, [f"no answer: {error}"]
        return provider.calls, differences(case, invoice)

    right, costs, latencies, tokens = 0, [], [], []
    with ThreadPoolExecutor(workers) as pool:
        for case, (calls, problems) in zip(cases, pool.map(read, cases), strict=True):
            right += not problems
            costs.append(sum((call.cost_usd for call in calls), Decimal(0)))
            latencies.append(sum(call.latency_ms for call in calls) / 1000)
            tokens.append(sum(call.tokens_in + call.tokens_out for call in calls))
            statuses = ", ".join(call.status for call in calls)
            print(f"{case.case_id}  {latencies[-1]:5.1f} s  {statuses}", flush=True)
            for problem in problems:
                print(f"    {problem}", flush=True)
    print(
        f"{model}:{thinking}  {right}/{len(cases)} invoices fully right, "
        f"mean {sum(latencies) / len(cases):.1f} s, max {max(latencies):.1f} s, "
        f"mean {sum(tokens) // len(cases)} tokens, mean ${sum(costs) / len(cases):.5f}"
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    default = f"{DEFAULT_MODEL}:{DEFAULT_THINKING}"
    parser.add_argument(
        "model", nargs="?", default=default, help="such as gemini-3.5-flash-lite:low"
    )
    parser.add_argument("--workers", type=int, default=3, help="invoices read at the same time")
    parser.add_argument("--timeout", type=int, default=API_TIMEOUT, help="seconds for each call")
    parser.add_argument(
        "--cases", nargs="+", default=[], metavar="CASE", help="only these, such as case-001"
    )
    arguments = parser.parse_args()
    model, _, chosen = arguments.model.partition(":")
    levels: tuple[Thinking, ...] = get_args(Thinking)
    thinking = next((level for level in levels if level == chosen), None)
    if thinking is None:
        parser.error(f"the thinking level must be one of {', '.join(levels)}")
    check(model, thinking, arguments.workers, arguments.timeout, arguments.cases)


if __name__ == "__main__":
    main()
