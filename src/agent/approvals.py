"""Requests to a human and their answers, in agent_db (docs/02-system-rfc.md, Section 3.1).

An answer is checked and stored here first. The paused run reads it when it is continued, so
nothing else can make the graph believe that somebody approved.
"""

from collections.abc import Mapping
from typing import Literal

import psycopg
from psycopg.rows import dict_row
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


class Answer(ContractModel):
    approval_id: Text
    decision: Literal["APPROVE", "REJECT"]
    approver_id: Text
    approver_role: Text
    reason: Text | None = None
    po_number: Text | None = None  # only for MISSING_PO
    lines: list[LineCorrection] = []  # only for LINE_MAPPING_CONFIRM


class AnswerRefused(Exception):
    """The answer does not fit the request. Nothing was stored."""

    def __init__(
        self,
        code: Literal["NOT_FOUND", "ALREADY_DECIDED", "WRONG_ROLE", "WAITING_FOR_INFO", "INVALID"],
        message: str,
    ) -> None:
        super().__init__(message)
        self.code = code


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


def record_answer(agent_db_url: str, answer: Answer) -> str:
    """Store the decision and its audit row together. Returns the thread_id of the paused run."""
    with psycopg.connect(agent_db_url, row_factory=dict_row) as conn:
        # The lock lets only one of two simultaneous answers win.
        request = conn.execute(
            """
            SELECT thread_id, hitl_reason, required_role, status, brief_json
            FROM approval_requests WHERE approval_id = %s FOR UPDATE
            """,
            (answer.approval_id,),
        ).fetchone()
        if request is None:
            raise AnswerRefused("NOT_FOUND", f"there is no request {answer.approval_id}")
        if request["status"] == "DECIDED":
            raise AnswerRefused("ALREADY_DECIDED", f"{answer.approval_id} is already decided")
        required_role = request["required_role"]
        allowed = _ROLES_FOR_AP if required_role == AP_ROLE else {required_role}
        if answer.approver_role not in allowed:
            raise AnswerRefused("WRONG_ROLE", f"this request needs the role {required_role}")
        if answer.decision == "APPROVE" and request["status"] == "INFO_REQUESTED":
            raise AnswerRefused("WAITING_FOR_INFO", "a question about this request is still open")
        if problem := _find_problem(answer, request["hitl_reason"], request["brief_json"]):
            raise AnswerRefused("INVALID", problem)

        conn.execute(
            """
            UPDATE approval_requests
            SET status = 'DECIDED', decision = %s, decided_by = %s, decided_at = now()
            WHERE approval_id = %s
            """,
            (answer.decision, answer.approver_id, answer.approval_id),
        )
        conn.execute(
            """
            INSERT INTO audit_logs (thread_id, step_name, actor, output_json)
            VALUES (%s, 'HITL_DECISION', %s, %s)
            """,
            (request["thread_id"], answer.approver_id, Jsonb(answer.model_dump(mode="json"))),
        )
        return str(request["thread_id"])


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
