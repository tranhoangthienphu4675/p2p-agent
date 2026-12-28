"""Requests to a human and their answers, in agent_db (docs/02-system-rfc.md, Sections 3.1 and 3.3).

An answer is checked and stored here first. The paused run reads it when it is continued, so
nothing else can make the graph believe that somebody approved.
"""

from collections.abc import Collection, Mapping
from datetime import UTC, datetime
from typing import Any, Literal

import psycopg
from psycopg.rows import class_row, dict_row
from psycopg.types.json import Jsonb
from pydantic import TypeAdapter

from agent.extractor import LineCorrection, LineMapping, confirm_lines
from agent.matching import AP_ROLE, HIGHEST_ROLE
from agent.models import Text
from mcp_odoo_server.schemas import PurchaseOrder
from shared.types import ContractModel, HitlReason

# With these reasons, APPROVE allows the bill. The MCP server has the same list.
WRITE_REASONS: frozenset[HitlReason] = frozenset(
    {"VARIANCE_APPROVAL", "INSUFFICIENT_POLICY_EVIDENCE"}
)
_ROLES_FOR_AP = {AP_ROLE, "MANAGER", HIGHEST_ROLE}
_MAPPINGS = TypeAdapter(list[LineMapping])

RefusalCode = Literal[
    "NOT_FOUND",
    "ALREADY_DECIDED",
    "WRONG_ROLE",
    "WAITING_FOR_INFO",
    "NO_OPEN_QUESTION",
    "ALREADY_RUNNING",
    "INVALID",
]


class Answer(ContractModel):
    approval_id: Text
    decision: Literal["APPROVE", "REJECT"]
    approver_id: Text
    approver_role: Text
    reason: Text | None = None
    po_number: Text | None = None  # only for MISSING_PO
    lines: list[LineCorrection] = []  # only for LINE_MAPPING_CONFIRM


class Question(ContractModel):
    """The approver wants to know more before deciding."""

    approval_id: Text
    decision: Literal["REQUEST_INFO"]
    approver_id: Text
    approver_role: Text
    question: Text


class Info(ContractModel):
    """The answer of accounts payable to a question: a note for the approver, nothing else."""

    approval_id: Text
    author_id: Text
    author_role: Text
    text: Text


class Note(ContractModel):
    kind: Literal["QUESTION", "ANSWER"]
    author: str
    text: str
    at: datetime


class OpenRequest(ContractModel):
    approval_id: str
    thread_id: str
    hitl_reason: HitlReason
    invoice_ref: str
    po_number: str | None
    required_role: str
    status: Literal["PENDING", "INFO_REQUESTED", "DECIDED"]


class ApprovalRequest(OpenRequest):
    info_notes: list[Note]
    brief_json: dict[str, Any]
    decision: Literal["APPROVE", "REJECT"] | None
    decided_by: str | None
    decided_at: datetime | None


class Refused(Exception):
    """The call does not fit the current state. Nothing was stored."""

    def __init__(self, code: RefusalCode, message: str) -> None:
        super().__init__(message)
        self.code: RefusalCode = code


def open_request(
    conn: psycopg.Connection,
    *,
    approval_id: str,
    thread_id: str,
    hitl_reason: HitlReason,
    payload_hash: str | None,
    invoice_ref: str,
    po_number: str | None,
    required_role: str,
    brief: Mapping[str, object],
) -> None:
    """A repeated step finds its own request and changes nothing."""
    conn.execute(
        """
        INSERT INTO approval_requests (approval_id, thread_id, hitl_reason, payload_hash,
                                       invoice_ref, po_number, required_role, brief_json)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (approval_id) DO NOTHING
        """,
        (
            approval_id,
            thread_id,
            hitl_reason,
            payload_hash,
            invoice_ref,
            po_number,
            required_role,
            Jsonb(brief),
        ),
    )


def list_requests(agent_db_url: str) -> list[OpenRequest]:
    """All requests that nobody has decided yet."""
    with (
        psycopg.connect(agent_db_url) as conn,
        conn.cursor(row_factory=class_row(OpenRequest)) as cursor,
    ):
        return cursor.execute(
            """
            SELECT approval_id, thread_id, hitl_reason, invoice_ref, po_number, required_role,
                   status
            FROM approval_requests WHERE status <> 'DECIDED' ORDER BY approval_id
            """
        ).fetchall()


def load_request(agent_db_url: str, thread_id: str) -> ApprovalRequest:
    """The latest request of the run."""
    with (
        psycopg.connect(agent_db_url) as conn,
        conn.cursor(row_factory=class_row(ApprovalRequest)) as cursor,
    ):
        request = cursor.execute(
            """
            SELECT approval_id, thread_id, hitl_reason, invoice_ref, po_number, required_role,
                   status, info_notes, brief_json, decision, decided_by, decided_at
            FROM approval_requests WHERE thread_id = %s ORDER BY approval_id DESC LIMIT 1
            """,
            (thread_id,),
        ).fetchone()
    if request is None:
        raise Refused("NOT_FOUND", f"there is no request for {thread_id}")
    return request


def record_answer(agent_db_url: str, thread_id: str, answer: Answer) -> None:
    """Store the decision together with its audit row."""
    with psycopg.connect(agent_db_url) as conn:
        request = _lock_request(conn, thread_id, answer.approval_id)
        _check_role(answer.approver_role, _roles_for(request["required_role"]))
        if answer.decision == "APPROVE" and request["status"] == "INFO_REQUESTED":
            raise Refused("WAITING_FOR_INFO", "a question about this request is still open")
        if problem := _find_problem(answer, request["hitl_reason"], request["brief_json"]):
            raise Refused("INVALID", problem)
        conn.execute(
            """
            UPDATE approval_requests
            SET status = 'DECIDED', decision = %s, decided_by = %s, decided_at = now()
            WHERE approval_id = %s
            """,
            (answer.decision, answer.approver_id, answer.approval_id),
        )
        _audit(conn, thread_id, "HITL_DECISION", answer.approver_id, answer)


def record_question(agent_db_url: str, thread_id: str, question: Question) -> None:
    """The run stays paused."""
    with psycopg.connect(agent_db_url) as conn:
        request = _lock_request(conn, thread_id, question.approval_id)
        _check_role(question.approver_role, _roles_for(request["required_role"]))
        if request["status"] == "INFO_REQUESTED":
            raise Refused("WAITING_FOR_INFO", "a question about this request is still open")
        _add_note(conn, question.approval_id, "QUESTION", question.approver_id, question.question)
        _audit(conn, thread_id, "HITL_QUESTION", question.approver_id, question)


def record_info(agent_db_url: str, thread_id: str, info: Info) -> None:
    """The request is open for a decision again."""
    with psycopg.connect(agent_db_url) as conn:
        request = _lock_request(conn, thread_id, info.approval_id)
        _check_role(info.author_role, {AP_ROLE})
        if request["status"] != "INFO_REQUESTED":
            raise Refused("NO_OPEN_QUESTION", "nobody has asked a question about this request")
        _add_note(conn, info.approval_id, "ANSWER", info.author_id, info.text)
        _audit(conn, thread_id, "HITL_INFO", info.author_id, info)


def load_answer(conn: psycopg.Connection, approval_id: str) -> Answer | None:
    """Null while nobody has decided."""
    row = conn.execute(
        """
        SELECT output_json
        FROM approval_requests JOIN audit_logs USING (thread_id)
        WHERE approval_id = %(approval_id)s AND status = 'DECIDED'
          AND step_name = 'HITL_DECISION' AND output_json->>'approval_id' = %(approval_id)s
        """,
        {"approval_id": approval_id},
    ).fetchone()
    return Answer.model_validate(row[0]) if row else None


def _lock_request(conn: psycopg.Connection, thread_id: str, approval_id: str) -> dict[str, Any]:
    """The undecided request. The lock lets only one of two simultaneous calls win."""
    with conn.cursor(row_factory=dict_row) as cursor:
        request = cursor.execute(
            """
            SELECT hitl_reason, required_role, status, brief_json
            FROM approval_requests WHERE thread_id = %s AND approval_id = %s FOR UPDATE
            """,
            (thread_id, approval_id),
        ).fetchone()
    if request is None:
        raise Refused("NOT_FOUND", f"{thread_id} has no request {approval_id}")
    if request["status"] == "DECIDED":
        raise Refused("ALREADY_DECIDED", f"{approval_id} is already decided")
    return request


def _roles_for(required_role: str) -> Collection[str]:
    return _ROLES_FOR_AP if required_role == AP_ROLE else {required_role}


def _check_role(role: str, allowed: Collection[str]) -> None:
    if role not in allowed:
        raise Refused("WRONG_ROLE", f"this needs the role {' or '.join(sorted(allowed))}")


def _add_note(
    conn: psycopg.Connection,
    approval_id: str,
    kind: Literal["QUESTION", "ANSWER"],
    author: str,
    text: str,
) -> None:
    """A question blocks the approval, and an answer opens it again."""
    note = Note(kind=kind, author=author, text=text, at=datetime.now(UTC))
    conn.execute(
        """
        UPDATE approval_requests SET status = %s, info_notes = info_notes || %s
        WHERE approval_id = %s
        """,
        (
            "INFO_REQUESTED" if kind == "QUESTION" else "PENDING",
            Jsonb([note.model_dump(mode="json")]),
            approval_id,
        ),
    )


def _audit(
    conn: psycopg.Connection, thread_id: str, step_name: str, actor: str, content: ContractModel
) -> None:
    conn.execute(
        "INSERT INTO audit_logs (thread_id, step_name, actor, output_json) VALUES (%s, %s, %s, %s)",
        (thread_id, step_name, actor, Jsonb(content.model_dump(mode="json"))),
    )


def _find_problem(answer: Answer, reason: HitlReason, brief: Mapping[str, object]) -> str | None:
    """Also refuses a value that would have no effect, so that nobody relies on it."""
    approved = answer.decision == "APPROVE"
    if answer.reason is None and (not approved or reason in WRITE_REASONS):
        return "a reason is required"
    if (answer.po_number is not None) != (approved and reason == "MISSING_PO"):
        return "po_number is required to approve MISSING_PO, and not allowed otherwise"
    if approved and reason == "LINE_MAPPING_CONFIRM":
        try:
            confirm_lines(
                _MAPPINGS.validate_python(brief["mappings"]),
                answer.lines,
                PurchaseOrder.model_validate(brief["order"]),
            )
        except ValueError as error:
            return str(error)
    elif answer.lines:
        return "lines are only allowed to approve LINE_MAPPING_CONFIRM"
    return None
