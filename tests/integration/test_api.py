"""The HTTP API and the command line, on the live stack with a prepared model."""

import json
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import psycopg
import pytest
from bench import CLEAN, IMAGE, VARIANCE, Bench, extraction
from fastapi.testclient import TestClient

from agent.approvals import Refused
from agent.odoo_tools import OdooTools
from api import cli
from api.main import create_app
from api.service import MAX_FILE_SIZE, Service, read_document

FILE = {"file": ("anything.txt", IMAGE.content, "text/plain")}


@pytest.fixture
def replies() -> list[str]:
    """What the model will answer, filled by the test."""
    return []


@pytest.fixture
def service(bench: Bench, replies: list[str]) -> Any:
    @asynccontextmanager
    async def connect(cache_dir: Path | None = None) -> AsyncIterator[Service]:
        async with bench.connect(iter(replies)) as graph:
            yield Service(graph, bench.db_url)

    return connect


@pytest.fixture
def api(service: Any) -> Iterator[TestClient]:
    with TestClient(create_app(service), base_url="http://localhost") as client:
        yield client


def submit(api: TestClient, replies: list[str], answer: str) -> dict[str, Any]:
    replies.append(answer)
    response = api.post("/invoices", files=FILE)
    assert response.status_code == 200, response.text
    return dict(response.json())


def test_a_clean_invoice(api: TestClient, replies: list[str]) -> None:
    run = submit(api, replies, extraction(CLEAN))
    assert (run["status"], run["decision"]) == ("FINISHED", "AUTO_APPROVED")
    assert (run["bill"]["state"], run["bill"]["amount_total"]) == ("draft", "677.45")
    assert api.get(f"/invoices/{run['thread_id']}").json() == run
    assert api.get("/approvals").json() == []


def test_question_answer_and_approval(api: TestClient, replies: list[str], bench: Bench) -> None:
    run = submit(api, replies, extraction(VARIANCE))
    assert (run["status"], run["bill"]) == ("WAITING_FOR_HUMAN", None)
    (request,) = api.get("/approvals").json()
    assert request["approval_id"] == run["approval_id"]
    url = f"/approvals/{run['thread_id']}"
    kim = {"approval_id": run["approval_id"], "approver_id": "kim", "approver_role": "MANAGER"}
    approve = kim | {"decision": "APPROVE", "reason": "Agreed"}
    ask = kim | {"decision": "REQUEST_INFO", "question": "Who agreed?"}
    info = {"approval_id": run["approval_id"], "author_id": "lee", "author_role": "AP"}
    info |= {"text": "Purchasing did."}

    def refused(path: str, body: dict[str, Any]) -> tuple[int, str]:
        response = api.post(path, json=body)
        return response.status_code, response.json()["code"]

    assert refused(f"{url}/info", info) == (409, "NO_OPEN_QUESTION")
    assert refused(url, ask | {"approver_role": "AP"}) == (403, "WRONG_ROLE")
    assert api.post(url, json=ask | {"question": " "}).status_code == 422
    assert api.post(url, json=ask).json() == run  # still waiting
    assert refused(url, approve) == (409, "WAITING_FOR_INFO")
    assert refused(url, ask) == (409, "WAITING_FOR_INFO")
    assert refused(f"{url}/info", info | {"author_role": "MANAGER"}) == (403, "WRONG_ROLE")
    assert bench.agent_bills() == 0

    notes = api.post(f"{url}/info", json=info).json()["info_notes"]
    assert [(note["kind"], note["author"], note["text"]) for note in notes] == [
        ("QUESTION", "kim", "Who agreed?"),
        ("ANSWER", "lee", "Purchasing did."),
    ]
    assert refused(url, approve | {"approval_id": "other:1"}) == (404, "NOT_FOUND")
    assert refused(url, approve | {"reason": None}) == (422, "INVALID")
    done = api.post(url, json=approve).json()
    assert (done["status"], done["bill"]["amount_total"]) == ("FINISHED", "617.94")
    assert refused(url, approve) == (409, "ALREADY_DECIDED")

    bench.thread_id = run["thread_id"]
    steps = bench.steps()
    assert [step for step in steps if step in ("HITL_QUESTION", "HITL_INFO")] == [
        "HITL_QUESTION",
        "HITL_INFO",
    ]
    assert steps.count("RESUME_AFTER_HITL") == 1  # neither of them woke the graph
    assert "Purchasing did." not in json.dumps(bench.audit()[-1]["output_json"])


def test_changes_in_odoo_are_seen_by_a_running_server(
    api: TestClient, replies: list[str], bench: Bench
) -> None:
    """The connection to the MCP server stays open and must not remember old answers."""
    run = submit(api, replies, extraction(VARIANCE))
    bench.enter_bill(VARIANCE, VARIANCE.truth.invoice_number, 617.94)
    body = {"approval_id": run["approval_id"], "decision": "APPROVE", "reason": "Fine"}
    body |= {"approver_id": "kim", "approver_role": "MANAGER"}
    done = api.post(f"/approvals/{run['thread_id']}", json=body).json()
    assert (done["decision"], done["bill"]) == ("REJECTED_DUPLICATE", None)


def test_a_crash_can_be_continued(
    api: TestClient, replies: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken(self: OdooTools, **arguments: Any) -> Any:
        raise RuntimeError("secret detail")

    replies.append(extraction(CLEAN))
    with monkeypatch.context() as patch:
        patch.setattr(OdooTools, "create_draft_bill", broken)
        response = api.post("/invoices", files=FILE)
    assert (response.status_code, response.json()["code"]) == (500, "CRASHED")
    assert "secret" not in response.text
    url = f"/invoices/{response.json()['thread_id']}"
    assert api.get(url).json()["status"] == "INTERRUPTED"
    done = api.post(f"{url}/continue").json()
    assert (done["status"], done["bill"]["state"]) == ("FINISHED", "draft")
    assert api.post(f"{url}/continue").json() == done


def test_an_invoice_is_not_run_twice_at_once(
    api: TestClient, replies: list[str], bench: Bench
) -> None:
    run = submit(api, replies, extraction(VARIANCE))
    url = f"/invoices/{run['thread_id']}/continue"
    with psycopg.connect(bench.db_url) as conn:
        lock = "SELECT pg_advisory_lock(hashtextextended(%s, 0))"
        conn.execute(lock, (f"run {run['thread_id']}",))
        response = api.post(url)
        assert (response.status_code, response.json()["code"]) == (409, "ALREADY_RUNNING")
    assert api.post(url).json() == run


def test_unknown_things(api: TestClient) -> None:
    for path in ("/invoices/nothing", "/approvals/nothing"):
        assert api.get(path).status_code == 404
    assert api.post("/invoices/nothing/continue").status_code == 404
    response = api.post("/invoices", files={"file": ("invoice.jpg", b"<html>", "image/jpeg")})
    assert (response.status_code, response.json()["code"]) == (422, "INVALID")
    assert api.get("/approvals", headers={"host": "evil.example"}).status_code == 400


@pytest.mark.parametrize(
    ("start", "mime_type"),
    [
        (b"\xff\xd8\xff\xe0", "image/jpeg"),
        (b"\x89PNG\r\n\x1a\n", "image/png"),
        (b"%PDF-1.7", "application/pdf"),
    ],
)
def test_file_types(start: bytes, mime_type: str) -> None:
    assert read_document(start).mime_type == mime_type
    with pytest.raises(Refused):
        read_document(start.ljust(MAX_FILE_SIZE + 1))


def test_the_command_line(
    service: Any,
    replies: list[str],
    bench: Bench,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(cli, "open_service", service)
    monkeypatch.setenv("AGENT_DB_URL", bench.db_url)
    monkeypatch.setenv("GEMINI_API_KEY", "not a key")  # the answers are prepared

    def call(*args: str) -> str:
        """The output, or the message with which the program ends."""
        monkeypatch.setattr("sys.argv", ["api.cli", *args])
        try:
            cli.main()
        except SystemExit as end:
            if end.code:
                return str(end.code)
        return capsys.readouterr().out

    file = tmp_path / "invoice"
    file.write_bytes(IMAGE.content)
    replies.append(extraction(VARIANCE))
    assert "WAITING_FOR_HUMAN" in call("submit", str(file))
    (request,) = bench.rows("approval_requests")
    approval_id, thread_id = request["approval_id"], request["thread_id"]
    kim = ("--by", "kim", "--role", "MANAGER")
    assert approval_id in call("list")
    shown = call("show", thread_id)
    assert "Summary by AI: The prices differ by 19.32 USD." in shown
    assert "- All price differences together: 19.32 USD." in shown
    assert "QUESTION by kim: Why?" in call("ask", approval_id, *kim, "--question", "Why?")
    assert call("approve", approval_id, *kim, "--reason", "ok").startswith("WAITING_FOR_INFO")
    assert "ANSWER by lee: So." in call(
        "inform", approval_id, "--by", "lee", "--role", "AP", "--text", "So."
    )
    assert call("approve", approval_id, *kim) == "INVALID: a reason is required"
    assert "draft, 617.94" in call("approve", approval_id, *kim, "--reason", "ok")
    assert "FINISHED" in call("status", thread_id)
    assert "0 open request(s)" in call("list")
    replies[:] = [extraction(CLEAN, steers_processing=True)]  # each command reads them anew
    held = call("submit", str(file))
    assert "hold       PROMPT_INJECTION: Text on the invoice" in held
    assert "no order, so not in Odoo" in held
    assert call("status", "nothing").startswith("NOT_FOUND")
