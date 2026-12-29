"""The comparison of prompts: what is sent, what is asked again and what counts as right."""

import io
from decimal import Decimal
from pathlib import Path

import pytest
from ablate_prompt import (
    EXAMPLES,
    FewShot,
    Job,
    ZeroShot,
    bad_scan,
    is_right,
    read_all,
    sees_cues,
    two_of_every_layout,
    without_correction,
)
from metrics import CaseResult
from PIL import Image
from run_eval import IMAGES, WORKERS, Gemini, RateLimit
from seed_fatura_to_odoo import MANIFEST
from truth import read_invoice

from agent.extractor import InvoiceSchema
from agent.providers import Document, ModelCall, ModelRequest, ModelUnavailable
from golden.models import Case, Manifest

CASES = Manifest.model_validate_json(MANIFEST.read_text("utf-8")).cases
CASE = CASES[0]
CALL = ModelCall(
    task="extract_structured",
    model="fake",
    status="OK",
    tokens_in=1000,
    tokens_out=100,
    latency_ms=2000,
    cost_usd=Decimal("0.001"),
)


def result_of(case: Case, calls: int = 1) -> CaseResult:
    return CaseResult(
        case_id=case.case_id,
        invoice=read_invoice(case),
        calls=[CALL] * calls,
        latency_ms=2000 * calls,
    )


def test_the_examples_are_no_golden_cases() -> None:
    answers = [
        InvoiceSchema.model_validate_json(path.read_text("utf-8"))
        for path in EXAMPLES.glob("*.json")
    ]
    assert len(answers) == len(list(EXAMPLES.glob("*.jpg"))) == 3
    assert not {answer.vendor_name for answer in answers} & {c.truth.vendor_name for c in CASES}
    assert not {f"train/{path.stem.split('-')[1]}" for path in EXAMPLES.glob("*.jpg")} & {
        case.source for case in CASES
    }


def test_the_examples_come_before_the_invoice(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "not a key")
    model = Gemini(RateLimit(0), tmp_path)
    document = Document(b"the invoice", "image/jpeg")
    request = ModelRequest("extract_structured", "Read.", None, document, {})
    plain, shown = ZeroShot(model, 1, 1), FewShot(model, 1, 1)
    usual, content = plain._content(request), shown._content(request)
    assert len(usual) == 1
    assert content[-1:] == usual  # and the rest does not change
    assert [item["type"] for item in content[:-1]] == ["text", "image", "text"] * 3 + ["text"]
    # Otherwise one variant would get the stored answers of the other.
    assert plain.model_for("extract_structured") != shown.model_for("extract_structured")


def test_a_poor_scan_is_always_the_same_and_complete() -> None:
    content = (IMAGES / f"{CASE.case_id}.jpg").read_bytes()
    scan = bad_scan(content, 1)
    assert scan == bad_scan(content, 1) != bad_scan(content, 2)
    before, after = (Image.open(io.BytesIO(item)) for item in (content, scan))
    assert (after.width, after.height) == (before.width + 40, before.height + 40)


def test_two_of_every_layout() -> None:
    chosen = [case.truth.vendor_name for case in two_of_every_layout(CASES)]
    assert len(chosen) == 38
    assert {chosen.count(name) for name in chosen} == {2}


def test_an_outage_is_asked_again() -> None:
    jobs = [Job("clean", ZeroShot, case, b"") for case in CASES[:3]]
    asked: list[str] = []

    def read_one(job: Job) -> CaseResult:
        asked.append(job.case.case_id)
        name = job.case.case_id
        if name == "case-003" or (name == "case-002" and asked.count(name) == 1):
            raise ModelUnavailable("503")
        return result_of(job.case)

    results = read_all(jobs, read_one, pause=0)
    assert [result and result.case_id for result in results] == ["case-001", "case-002", None]
    assert [asked.count(name) for name in ("case-001", "case-002", "case-003")] == [1, 2, 5]


def test_a_used_up_quota_ends_the_run(capsys: pytest.CaptureFixture[str]) -> None:
    asked = []

    def read_one(job: Job) -> CaseResult:
        asked.append(job.case.case_id)
        raise ModelUnavailable("429: limit: 500 requests per day on Free Tier")

    jobs = [Job("clean", ZeroShot, case, b"") for case in CASES]
    assert read_all(jobs, read_one, pause=0) == [None] * 80
    assert len(asked) <= WORKERS
    assert "round 2" not in capsys.readouterr().out


def test_without_correction_only_the_first_answer_counts() -> None:
    once, twice = result_of(CASE), result_of(CASE, calls=2)
    assert without_correction(once) == once
    first = without_correction(twice)
    assert (first.invoice, len(first.calls), first.latency_ms) == (None, 1, 2000)


def test_an_invoice_without_a_mistake() -> None:
    assert is_right(CASE, result_of(CASE))
    for change in ({"vendor_name": "Logo"}, {"lines": read_invoice(CASES[1]).lines}):
        wrong = result_of(CASE)
        assert wrong.invoice
        wrong.invoice = wrong.invoice.model_copy(update=change)
        assert not is_right(CASE, wrong)


def test_a_lost_full_stop_is_a_mistake_of_its_own_kind() -> None:
    result = result_of(CASE)
    assert result.invoice
    line = result.invoice.lines[0]
    assert line.description.endswith(".")
    line.description = line.description.removesuffix(".")
    assert not is_right(CASE, result)
    assert is_right(CASE, result, full_stops=False)
    line.description = line.description[1:]
    assert not is_right(CASE, result, full_stops=False)


def test_the_signs_of_fraud() -> None:
    assert all(sees_cues(case, result_of(case)) for case in CASES)
    for name in ("steers_processing", "announces_bank_change"):
        wrong = result_of(CASE)
        assert wrong.invoice
        wrong.invoice = wrong.invoice.model_copy(update={name: True})
        assert not sees_cues(CASE, wrong)
