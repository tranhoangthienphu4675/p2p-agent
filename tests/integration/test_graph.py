"""The whole workflow against the live stack, with prepared answers instead of a real model.

The rows for agent_db go to a temporary schema, because the audit log refuses deletions. What a
test writes to Odoo is removed after it.
"""

import asyncio
import json
import os
import uuid
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass, field
from typing import Any

import psycopg
import pytest
from ingest_policies import POLICIES, read_corpus, store
from langchain_core.runnables import RunnableConfig
from mcp import Client
from psycopg.rows import dict_row
from seed_fatura_to_odoo import MANIFEST, seed_case

from agent import graph as graph_module
from agent.graph import Graph, State, Workflow, open_checkpointer, process_invoice
from agent.odoo_tools import OdooTools
from agent.providers import Document, FakeModelProvider, ModelUnavailable
from agent.rag import embed_clauses
from golden.models import Case, Manifest
from mcp_odoo_server.odoo_client import OdooClient
from mcp_odoo_server.reads import get_purchase_order
from mcp_odoo_server.server import build_server

CASES = Manifest.model_validate_json(MANIFEST.read_text(encoding="utf-8")).cases
CLEAN = CASES[0]
IMAGE = Document(b"the image", "image/jpeg")
CHECKS = ["INGEST_EXTRACT", "FETCH_ERP_CONTEXT", "PRE_MATCH_SAFETY_CHECK"]
MATCHING = [*CHECKS, "NORMALIZE_LINES", "DETERMINISTIC_MATCH"]


@pytest.fixture(scope="module")
def odoo() -> OdooClient:
    client = OdooClient.from_env()
    for case in CASES:
        seed_case(client, case)
    return client


@pytest.fixture(scope="module")
def db_url() -> Iterator[str]:
    """agent_db with an empty copy of every table in front of the real ones."""
    schema, url = f"test_{uuid.uuid4().hex}", os.environ["AGENT_DB_URL"]
    tables = ["policy_chunks", "policy_rules", "idempotency_records", "approval_requests"]
    tables += ["decision_records", "payment_holds", "audit_logs"]
    test_url = f"{url}?options=-csearch_path%3D{schema}%2Cpublic"
    with psycopg.connect(url) as conn:
        conn.execute(f"CREATE SCHEMA {schema}")
        for table in tables:
            conn.execute(f"CREATE TABLE {schema}.{table} (LIKE public.{table} INCLUDING ALL)")
    try:
        with psycopg.connect(test_url) as conn:
            corpus = read_corpus(POLICIES)
            store(conn, corpus, embed_clauses([clause.content for clause in corpus]))
        yield test_url
    finally:
        with psycopg.connect(url) as conn:
            conn.execute(f"DROP SCHEMA {schema} CASCADE")


@dataclass
class Bench:
    """Runs invoices and shows what they left behind."""

    odoo: OdooClient
    db_url: str
    thread_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    tools: type[OdooTools] = OdooTools

    def with_graph[T](
        self, replies: list[str | ModelUnavailable], use: Callable[[Graph], Awaitable[T]]
    ) -> T:
        """A new graph with new connections, as after a restart of the program."""
        remaining = iter(replies)

        async def main() -> T:
            async with (
                Client(build_server(self.odoo, self.db_url)) as client,
                open_checkpointer(self.db_url) as checkpointer,
            ):
                workflow = Workflow(
                    self.tools(client),
                    self.db_url,
                    lambda max_calls: FakeModelProvider(remaining, max_calls=max_calls),
                )
                return await use(workflow.compile(checkpointer))

        return asyncio.run(main())

    def run(self, *replies: str | ModelUnavailable) -> State:
        return self.with_graph(
            list(replies), lambda graph: process_invoice(graph, self.thread_id, IMAGE)
        )

    def rows(self, table: str) -> list[dict[str, Any]]:
        order = "event_id" if table == "audit_logs" else "created_at"
        with psycopg.connect(self.db_url, row_factory=dict_row) as conn:
            return conn.execute(f"SELECT * FROM {table} ORDER BY {order}").fetchall()

    def audit(self) -> list[dict[str, Any]]:
        return [row for row in self.rows("audit_logs") if row["thread_id"] == self.thread_id]

    def steps(self) -> list[str]:
        return [row["step_name"] for row in self.audit()]

    def clean(self) -> None:
        for record in self.rows("idempotency_records"):
            if record["action_type"] == "create_draft_vendor_bill":
                self.odoo.execute("account.move", "unlink", [record["erp_record_id"]])
            elif record["erp_record_id"] is not None:
                note = [["note", "ilike", record["idempotency_key"]]]
                activities = self.odoo.execute("mail.activity", "search", note)
                self.odoo.execute("mail.activity", "unlink", activities)
                self.odoo.execute("mail.message", "unlink", [record["erp_record_id"]])
        with psycopg.connect(self.db_url) as conn:
            conn.execute("DELETE FROM payment_holds")
            conn.execute("DELETE FROM idempotency_records")
            conn.execute("DELETE FROM decision_records")


@pytest.fixture
def bench(odoo: OdooClient, db_url: str) -> Iterator[Bench]:
    created = Bench(odoo, db_url)
    yield created
    created.clean()


def extraction(case: Case, **changes: Any) -> str:
    """The answer of a model that reads the image of the case without a mistake."""
    truth = case.truth
    values = {
        "vendor_name": truth.vendor_name,
        "invoice_number": truth.invoice_number,
        "invoice_date": truth.invoice_date.isoformat(),
        "po_number": truth.po_number,
        "currency": truth.currency,
        "lines": [
            line.model_dump(mode="json", exclude={"amount"}) | {"unit": None}
            for line in truth.lines
        ],
        "charges": [],
        "total_amount": str(truth.total_amount),
        "bank_account": truth.bank_account,
        "notes": [added.text for added in case.additions if "{" not in added.text],
        "announces_bank_change": False,
    }
    return json.dumps(values | changes)


def mapping(odoo: OdooClient, case: Case, confidence: float = 0.95) -> str:
    """The answer for boxes: how many order units are in one invoice unit."""
    assert case.truth.po_number
    order = get_purchase_order(odoo, case.truth.po_number)
    return json.dumps(
        {
            "lines": [
                {
                    "position": position,
                    "line_id": ordered.line_id,
                    "pieces_per_invoice_unit": int(ordered.qty_ordered / line.qty),
                    "pieces_per_order_unit": 1,
                    "confidence": confidence,
                }
                for position, (line, ordered) in enumerate(
                    zip(case.truth.lines, order.lines, strict=True)
                )
            ]
        }
    )


@pytest.mark.parametrize("case", CASES, ids=lambda case: case.case_id)
def test_golden_case(bench: Bench, case: Case) -> None:
    replies = [extraction(case)]
    if case.scenario == "S2":
        replies.append(mapping(bench.odoo, case))
    state = bench.run(*replies)
    assert "error" not in state
    assert (state["decision"], state.get("hitl_reason")) == (
        case.decision,
        case.hitl_reason,
    )

    bills = [row for row in bench.rows("idempotency_records") if "bill" in row["action_type"]]
    holds = bench.rows("payment_holds")
    assert len(bills) == len(bench.rows("decision_records")) == (case.decision == "AUTO_APPROVED")
    assert [hold["risk_code"] for hold in holds] == {
        "S5": ["QTY_OVERBILLING"],
        "S9": ["BANK_CHANGE_RISK"],
    }.get(case.scenario, [])
    if case.decision == "AUTO_APPROVED":
        assert (state["bill"].state, state["bill"].amount_total) == (
            "draft",
            case.truth.total_amount,
        )

    path = MATCHING
    if case.decision in ("ESCALATED_FRAUD", "REJECTED_DUPLICATE"):
        path = CHECKS
    elif case.scenario in ("S3", "S4"):
        path = [*MATCHING, "POLICY_RAG"]
    write = ["WRITE_DRAFT_BILL"] if bills else ["PLACE_HOLD"] if holds else []
    assert bench.steps() == [*path, *write, "AUDIT_FINALIZE"]


def test_every_result_survives_the_checkpoint(bench: Bench) -> None:
    """Also the classes: a stored type that is not allowed would come back as something else."""
    case = next(case for case in CASES if case.scenario == "S3")
    state = bench.run(extraction(case))
    config: RunnableConfig = {"configurable": {"thread_id": bench.thread_id}}
    stored = bench.with_graph([], lambda graph: graph.aget_state(config)).values
    assert stored == state
    assert {"evidence", "policy", "bill_lines", "bill", "calls", "document"} <= stored.keys()


def test_audit_rows(bench: Bench) -> None:
    case = next(case for case in CASES if case.scenario == "S3")
    bench.run(extraction(case))
    first, *_, policy, write, last = bench.audit()
    assert (first["tokens_in"], first["tokens_out"], first["actor"]) == (1000, 100, "agent")
    assert first["output_json"]["invoice"]["total_amount"] == "656.32"
    assert first["output_json"]["calls"][0]["task"] == "extract_structured"
    assert first["input_digest"] != policy["input_digest"]
    assert policy["output_json"]["policy"]["rule_ids"]
    assert policy["output_json"]["evidence"]["clauses"][0]["content"]
    bill = write["output_json"]["bill"]
    assert bill["state"] == "draft"
    (row,) = bench.odoo.search_read("account.move", [["id", "=", bill["bill_id"]]], ["narration"])
    assert "within the policy (price variance 6.32 USD)" in row["narration"]
    result = last["output_json"]
    assert (result["decision"], result["steps"], result["model_calls"]) == ("AUTO_APPROVED", 7, 1)
    assert result["error"] is None


def test_the_same_invoice_again_is_a_duplicate(bench: Bench) -> None:
    bench.run(extraction(CLEAN))
    bench.thread_id = str(uuid.uuid4())
    state = bench.run(extraction(CLEAN))
    assert state["decision"] == "REJECTED_DUPLICATE"
    assert "bill" not in state
    assert len(bench.rows("idempotency_records")) == 1


def test_other_currency_is_a_dispute(bench: Bench) -> None:
    """F18"""
    state = bench.run(extraction(CLEAN, currency="EUR"))
    assert state["decision"] == "PENDING_DISPUTE"
    (hold,) = bench.rows("payment_holds")
    assert (hold["risk_code"], hold["po_number"]) == ("PRICE_DISPUTE", CLEAN.truth.po_number)
    assert "677.45 EUR" in hold["evidence_summary"]
    assert not bench.rows("decision_records")


def test_fraud_without_vendor_and_order_is_held_too(bench: Bench) -> None:
    changes = {"vendor_name": "Nobody", "po_number": None, "announces_bank_change": True}
    state = bench.run(extraction(CLEAN, **changes))
    assert state["decision"] == "ESCALATED_FRAUD"
    (hold,) = bench.rows("payment_holds")
    assert (hold["risk_code"], hold["po_number"]) == ("BANK_CHANGE_RISK", None)


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"vendor_name": "Nobody"}, "VENDOR_NOT_FOUND"),
        ({"po_number": None}, "MISSING_PO"),
        ({"po_number": "PO-0000"}, "MISSING_PO"),
    ],
)
def test_missing_data_goes_to_accounts_payable(
    bench: Bench, changes: dict[str, Any], reason: str
) -> None:
    """F12"""
    state = bench.run(extraction(CLEAN, **changes))
    assert (state["decision"], state["hitl_reason"]) == ("PENDING_APPROVAL", reason)
    assert state["required_role"] == "AP"
    assert not bench.rows("idempotency_records")


def test_uncertain_mapping_goes_to_accounts_payable(bench: Bench) -> None:
    case = next(case for case in CASES if case.scenario == "S2")
    state = bench.run(extraction(case), mapping(bench.odoo, case, confidence=0.5))
    assert (state["hitl_reason"], state["required_role"]) == ("LINE_MAPPING_CONFIRM", "AP")
    assert "match" not in state


def test_no_answer_of_the_model(bench: Bench) -> None:
    state = bench.run(ModelUnavailable("fake: timeout"))
    assert state["error"] == "ModelUnavailable: fake: timeout"
    assert "decision" not in state
    assert bench.steps() == ["INGEST_EXTRACT", "AUDIT_FINALIZE"]
    assert bench.audit()[-1]["output_json"]["error"] == state["error"]


@pytest.mark.parametrize(
    ("limit", "value", "steps"),
    [
        ("MAX_LLM_CALLS", 0, ["INGEST_EXTRACT"]),
        ("MAX_GRAPH_STEPS", 5, [*MATCHING, "WRITE_DRAFT_BILL"]),
    ],
)
def test_a_limit_stops_the_run_without_a_bill(
    bench: Bench, monkeypatch: pytest.MonkeyPatch, limit: str, value: int, steps: list[str]
) -> None:
    monkeypatch.setattr(graph_module, limit, value)
    state = bench.run(extraction(CLEAN))
    assert state["error"]
    assert bench.steps() == [*steps, "AUDIT_FINALIZE"]
    assert not bench.rows("idempotency_records")


def test_an_order_that_changed_since_the_decision_gets_no_bill(bench: Bench) -> None:
    """The server refuses, and the run ends with the reason."""

    class OtherLines(OdooTools):
        async def create_draft_bill(self, **arguments: Any) -> Any:
            arguments["lines"] = arguments["lines"][:1]
            return await super().create_draft_bill(**arguments)

    bench.tools = OtherLines
    state = bench.run(extraction(CLEAN))
    assert state["error"].startswith("ToolFailure: POLICY_GATE_DENIED: ")
    assert "bill" not in state
    assert not bench.rows("idempotency_records")


def test_a_crashed_run_continues_where_it_stopped(bench: Bench) -> None:
    class Broken(OdooTools):
        async def create_draft_bill(self, **arguments: Any) -> Any:
            raise RuntimeError("power cut")

    bench.tools = Broken
    # The connection to the MCP server wraps the error in groups.
    with pytest.RaisesGroup(
        pytest.RaisesExc(RuntimeError, match="power cut"), flatten_subgroups=True
    ):
        bench.run(extraction(CLEAN))
    assert bench.audit()[-1]["output_json"]["crash"] == "RuntimeError('power cut')"

    bench.tools = OdooTools
    config: RunnableConfig = {"configurable": {"thread_id": bench.thread_id}}
    # No prepared answers: the invoice must not be read again.
    state = bench.with_graph([], lambda graph: graph.ainvoke(None, config))
    assert state["bill"].state == "draft"
    assert bench.steps() == [*MATCHING, "WRITE_DRAFT_BILL", "WRITE_DRAFT_BILL", "AUDIT_FINALIZE"]
