"""Runs invoices for the HTTP API and the command line (docs/03-contracts-mcp.md, Section 6)."""

import asyncio
import os
import sys
import uuid
from collections.abc import AsyncIterator, Awaitable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import psycopg
from langchain_core.runnables import RunnableConfig
from mcp import Client, StdioServerParameters

from agent.approvals import Answer, Refused, load_answer, record_answer
from agent.graph import (
    Graph,
    State,
    Workflow,
    continue_invoice,
    open_checkpointer,
    process_invoice,
)
from agent.odoo_tools import OdooTools
from agent.providers import Document, GeminiProvider
from mcp_odoo_server.schemas import DraftBillResult, HoldResult
from shared.types import ContractModel, Decision, HitlReason

MAX_FILE_SIZE = 10 * 1024 * 1024
_FILE_TYPES = {
    b"\xff\xd8\xff": "image/jpeg",
    b"\x89PNG\r\n\x1a\n": "image/png",
    b"%PDF-": "application/pdf",
}
# The server gets no other variable, in particular not the key of the model.
_SERVER_VARIABLES = ("ODOO_URL", "ODOO_DB", "ODOO_USER", "ODOO_PASSWORD", "AGENT_DB_URL")


Status = Literal["FINISHED", "WAITING_FOR_HUMAN", "INTERRUPTED"]


class Run(ContractModel):
    """Where an invoice is, and what came out."""

    thread_id: str
    status: Status
    decision: Decision | None
    hitl_reason: HitlReason | None
    required_role: str | None
    approval_id: str | None  # of the request that waits for an answer
    bill: DraftBillResult | None
    hold: HoldResult | None
    hold_reason: str | None
    error: str | None


class RunCrashed(Exception):
    """A bug or a broken setup. The run can be continued once the cause is gone."""

    def __init__(self, thread_id: str) -> None:
        super().__init__(f"the run {thread_id} was interrupted")
        self.thread_id = thread_id


@dataclass(frozen=True)
class Service:
    graph: Graph
    agent_db_url: str

    async def submit(self, content: bytes) -> Run:
        document, thread_id = read_document(content), str(uuid.uuid4())
        async with self._alone(thread_id):
            await self._watch(thread_id, process_invoice(self.graph, thread_id, document))
        return await self.get(thread_id)

    async def decide(self, thread_id: str, answer: Answer) -> Run:
        async with self._alone(thread_id):
            await asyncio.to_thread(record_answer, self.agent_db_url, thread_id, answer)
            await self._watch(thread_id, continue_invoice(self.graph, thread_id))
        return await self.get(thread_id)

    async def resume(self, thread_id: str) -> Run:
        """Go on after a crash."""
        await self.get(thread_id)  # refuses an unknown run
        async with self._alone(thread_id):
            await self._watch(thread_id, continue_invoice(self.graph, thread_id))
        return await self.get(thread_id)

    async def get(self, thread_id: str) -> Run:
        config: RunnableConfig = {"configurable": {"thread_id": thread_id}}
        snapshot = await self.graph.aget_state(config)
        state = snapshot.values
        if not state:
            raise Refused("NOT_FOUND", f"there is no run {thread_id}")
        waiting = snapshot.next == ("RESUME_AFTER_HITL",) and not await asyncio.to_thread(
            self._is_answered, state["approval_id"]
        )
        status: Status = "INTERRUPTED"
        if waiting:
            status = "WAITING_FOR_HUMAN"
        elif not snapshot.next:
            status = "FINISHED"
        return Run(
            thread_id=thread_id,
            status=status,
            decision=state.get("decision"),
            hitl_reason=state.get("hitl_reason"),
            required_role=state.get("required_role"),
            approval_id=state["approval_id"] if waiting else None,
            bill=state.get("bill"),
            hold=state.get("hold"),
            hold_reason=state.get("hold_reason"),
            error=state.get("error"),
        )

    def _is_answered(self, approval_id: str) -> bool:
        with psycopg.connect(self.agent_db_url) as conn:
            return load_answer(conn, approval_id) is not None

    async def _watch(self, thread_id: str, run: Awaitable[State]) -> None:
        try:
            await run
        except Exception as error:
            raise RunCrashed(thread_id) from error

    @asynccontextmanager
    async def _alone(self, thread_id: str) -> AsyncIterator[None]:
        """Keeps other programs from running the same invoice. A crash frees the lock."""
        async with await psycopg.AsyncConnection.connect(
            self.agent_db_url, autocommit=True
        ) as conn:
            cursor = await conn.execute(
                "SELECT pg_try_advisory_lock(hashtextextended(%s, 0))", (f"run {thread_id}",)
            )
            row = await cursor.fetchone()
            if row is None or not row[0]:
                raise Refused("ALREADY_RUNNING", f"{thread_id} is being processed right now")
            yield


def read_document(content: bytes) -> Document:
    """Goes by the content, because the name and type of an upload can be anything."""
    if len(content) > MAX_FILE_SIZE:
        raise Refused("INVALID", "the file is larger than 10 MB")
    for start, mime_type in _FILE_TYPES.items():
        if content.startswith(start):
            return Document(content, mime_type)
    raise Refused("INVALID", "the file is not a JPEG, PNG or PDF")


@asynccontextmanager
async def open_service(cache_dir: Path | None = None) -> AsyncIterator[Service]:
    """With the real model, and the MCP server as a program of its own."""
    agent_db_url = os.environ["AGENT_DB_URL"]
    server = StdioServerParameters(
        command=sys.executable,
        args=["-m", "mcp_odoo_server.server"],
        env={name: os.environ[name] for name in _SERVER_VARIABLES},
    )
    async with Client(server) as client, open_checkpointer(agent_db_url) as checkpointer:
        workflow = Workflow(
            OdooTools(client),
            agent_db_url,
            lambda max_calls, max_tokens: GeminiProvider(
                max_calls=max_calls, max_tokens=max_tokens, cache_dir=cache_dir
            ),
        )
        yield Service(workflow.compile(checkpointer), agent_db_url)
