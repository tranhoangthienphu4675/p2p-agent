"""The API as commands, without a running web server.

uv run --env-file .env python -m api.cli submit data/golden/images/case-001.jpg
uv run --env-file .env python -m api.cli --help
"""

import argparse
import asyncio
import os
import sys
import traceback
from collections.abc import Awaitable, Callable
from pathlib import Path

from pydantic import ValidationError

from agent.approvals import (
    Answer,
    ApprovalRequest,
    Info,
    Question,
    Refused,
    list_requests,
    load_request,
    record_info,
    record_question,
)
from agent.providers import MissingKey, gemini_key
from api.service import Run, RunCrashed, Service, open_service

CACHE = Path(".cache/llm")


def main() -> None:
    args = _parse()
    try:
        if "cache" in args:  # the commands that need the model
            gemini_key()  # stop here instead of in the middle of a run
        args.command(args)
    except MissingKey as problem:
        sys.exit(str(problem))
    except Refused as refusal:
        sys.exit(f"{refusal.code}: {refusal}")
    except ValidationError as error:
        sys.exit("\n".join(f"{item['loc'][-1]}: {item['msg']}" for item in error.errors()))


def _parse() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="api.cli", description="Process invoices and answer approval requests."
    )
    commands = parser.add_subparsers(required=True, metavar="COMMAND")

    def add(
        name: str, command: Callable[[argparse.Namespace], None], help: str, target: str
    ) -> argparse.ArgumentParser:
        sub = commands.add_parser(name, help=help)
        if target:
            sub.add_argument(target)
        sub.set_defaults(command=command)
        return sub

    submit = add("submit", _submit, "process an invoice file", "file")
    go_on = add("continue", _continue, "go on after a crash", "thread_id")
    add("status", _status, "show the result of a run", "thread_id")
    add("list", _list, "show the open requests", "")
    add("show", _show, "show the latest request of a run", "thread_id")
    approve = add("approve", _decide, "approve a request", "approval_id")
    reject = add("reject", _decide, "reject a request", "approval_id")
    ask = add("ask", _ask, "ask for more information", "approval_id")
    inform = add("inform", _inform, "answer a question", "approval_id")

    for sub in (submit, go_on, approve, reject):
        sub.add_argument(
            "--cache", action="store_true", help=f"reuse the answers of the model in {CACHE}"
        )
    for sub in (approve, reject, ask, inform):
        sub.add_argument("--by", required=True, metavar="NAME")
        sub.add_argument("--role", required=True, help="AP, MANAGER or DIRECTOR")
    for sub, decision in ((approve, "APPROVE"), (reject, "REJECT")):
        sub.set_defaults(decision=decision, po_number=None, line=[])
        sub.add_argument("--reason")
    approve.add_argument("--po-number", help="for MISSING_PO")
    approve.add_argument(
        "--line",
        action="append",
        type=_parse_line,
        metavar="POSITION:LINE_ID:PO_UNITS",
        help="for LINE_MAPPING_CONFIRM, for example 0:123:5 if one box has 5 order units",
    )
    ask.add_argument("--question", required=True)
    inform.add_argument("--text", required=True)
    return parser.parse_args()


def _parse_line(text: str) -> dict[str, str]:
    parts = text.split(":")
    if len(parts) != 3:
        raise argparse.ArgumentTypeError("expected POSITION:LINE_ID:PO_UNITS")
    return dict(zip(("position", "line_id", "po_units"), parts, strict=True))


# --- Commands ---


def _submit(args: argparse.Namespace) -> None:
    content = Path(args.file).read_bytes()
    _run(lambda service: service.submit(content), args.cache)


def _continue(args: argparse.Namespace) -> None:
    _run(lambda service: service.resume(args.thread_id), args.cache)


def _status(args: argparse.Namespace) -> None:
    _run(lambda service: service.get(args.thread_id))


def _decide(args: argparse.Namespace) -> None:
    answer = Answer.model_validate(
        {
            "approval_id": args.approval_id,
            "decision": args.decision,
            "approver_id": args.by,
            "approver_role": args.role,
            "reason": args.reason,
            "po_number": args.po_number,
            "lines": args.line,
        }
    )
    _run(lambda service: service.decide(_thread_id(args), answer), args.cache)


def _ask(args: argparse.Namespace) -> None:
    question = Question(
        approval_id=args.approval_id,
        decision="REQUEST_INFO",
        approver_id=args.by,
        approver_role=args.role,
        question=args.question,
    )
    record_question(_db_url(), _thread_id(args), question)
    _print_request(load_request(_db_url(), _thread_id(args)))


def _inform(args: argparse.Namespace) -> None:
    info = Info(
        approval_id=args.approval_id, author_id=args.by, author_role=args.role, text=args.text
    )
    record_info(_db_url(), _thread_id(args), info)
    _print_request(load_request(_db_url(), _thread_id(args)))


def _list(args: argparse.Namespace) -> None:
    requests = list_requests(_db_url())
    for request in requests:
        print(
            f"{request.approval_id}  {request.hitl_reason}  invoice {request.invoice_ref}  "
            f"for {request.required_role}  {request.status}"
        )
    print(f"{len(requests)} open request(s)")


def _show(args: argparse.Namespace) -> None:
    _print_request(load_request(_db_url(), args.thread_id))


# --- Helpers ---


def _run(use: Callable[[Service], Awaitable[Run]], cache: bool = False) -> None:
    async def run() -> int | str:
        async with open_service(CACHE if cache else None) as service:
            # Handled in here, because the connection to the MCP server would wrap the errors.
            try:
                _print_run(await use(service))
            except Refused as refusal:
                return f"{refusal.code}: {refusal}"
            except RunCrashed as crash:
                traceback.print_exception(crash)
                return f"To go on: api.cli continue {crash.thread_id}"
        return 0

    sys.exit(asyncio.run(run()))


def _db_url() -> str:
    return os.environ["AGENT_DB_URL"]


def _thread_id(args: argparse.Namespace) -> str:
    """An approval_id is the thread_id and a number, so nobody has to type both."""
    return str(args.approval_id).rpartition(":")[0]


def _print_run(run: Run) -> None:
    print(f"run        {run.thread_id}")
    print(f"status     {run.status}")
    print(f"decision   {run.decision}")
    if run.bill:
        print(f"bill       {run.bill.bill_id}, {run.bill.state}, {run.bill.amount_total}")
    if run.hold:
        note = run.hold.erp_record_id
        print(f"hold       {run.hold_reason}")
        print(f"           {f'note {note} on the order' if note else 'no order, so not in Odoo'}")
    if run.error:
        print(f"error      {run.error}")
    if run.approval_id:
        print(f"request    {run.approval_id}: {run.hitl_reason} for {run.required_role}")
        print(f"\nTo read it: api.cli show {run.thread_id}")


def _print_request(request: ApprovalRequest) -> None:
    brief = request.brief_json
    invoice, order = brief["invoice"], brief["order"]
    print(f"Request {request.approval_id}: {request.status}, for {request.required_role}")
    print(
        f"Invoice {request.invoice_ref} of {invoice['vendor_name']}, {invoice['invoice_date']}, "
        f"{invoice['total_amount']} {invoice['currency']}, order {request.po_number}"
    )
    print(f"\n{brief['question']}")
    if brief["summary"]:
        print(f"\nSummary by AI: {brief['summary']}")
    print("\nOpen points:")
    for point in brief["points"]:
        print(f"- {point}")
    if request.hitl_reason == "LINE_MAPPING_CONFIRM":
        print("\nOrder lines:")
        for line in order["lines"]:
            print(f"- {line['line_id']}: {line['name']}, {line['qty_ordered']} {line['uom']}")
    for citation in brief["citations"]:
        print(f"\n{citation['doc_id']} {citation['clause_id']}:\n{citation['excerpt']}")
    for note in request.info_notes:
        print(f"\n{note.kind} by {note.author}: {note.text}")
    if request.decision:
        print(f"\n{request.decision} by {request.decided_by}")


if __name__ == "__main__":
    main()
