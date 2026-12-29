"""Take the golden invoices from the image to the decision and compare it with the expected one.

    uv run --env-file .env python scripts/check_decisions.py [--no-cache]

It sends the synthetic invoice images to Google and needs the Docker stack with the golden data. It
only reads from Odoo and agent_db: no bill, no hold, no approval request.
"""

import argparse
import os
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from time import perf_counter

import psycopg

from agent.extractor import extract_invoice, map_lines, mapped_lines
from agent.guardrails import steering_signs
from agent.matching import check_safety, evaluate_policy, match_invoice, required_rules
from agent.providers import Document, GeminiProvider, ModelCall, ModelProvider
from agent.rag import find_evidence, load_rules, rewrite_with
from golden.models import Case, Manifest
from mcp_odoo_server.errors import ToolFailure
from mcp_odoo_server.odoo_client import OdooClient
from mcp_odoo_server.reads import (
    get_purchase_order,
    get_vendor_profile,
    list_existing_bills,
    list_goods_receipts,
)
from mcp_odoo_server.schemas import PurchaseOrder, VendorProfile
from shared.types import Decision, HitlReason

ROOT = Path(__file__).parents[1]
GOLDEN = ROOT / "data/golden"
CACHE = ROOT / ".cache/llm"


@dataclass
class Outcome:
    decision: Decision
    hitl_reason: HitlReason | None = None
    why: str = ""
    calls: list[ModelCall] = field(default_factory=list)
    seconds: float = 0


def decide(image: bytes, provider: ModelProvider, odoo: OdooClient) -> Outcome:
    """The steps of docs/02-system-rfc.md, Section 3, up to the decision. The graph is PR 8."""
    invoice = extract_invoice(provider, Document(image, "image/jpeg"))
    header = invoice.header()
    if signs := steering_signs(invoice):
        return Outcome("ESCALATED_FRAUD", why="; ".join(signs))

    vendor, order = _find_vendor(odoo, invoice.vendor_name), _find_order(odoo, invoice.po_number)
    bills = list_existing_bills(odoo, vendor.vendor_id).bills if vendor else []
    safety = check_safety(header, vendor, order, bills)
    if safety.decision is not None:
        return Outcome(safety.decision, safety.hitl_reason, ", ".join(safety.hits))
    assert order is not None  # a missing order is a safety hit

    mappings = map_lines(provider, invoice, order)
    if problems := [mapping.problem or "" for mapping in mappings if not mapping.confirmed]:
        return Outcome("PENDING_APPROVAL", "LINE_MAPPING_CONFIRM", "; ".join(problems))

    receipts = list_goods_receipts(odoo, order.po_number)
    with psycopg.connect(os.environ["AGENT_DB_URL"]) as conn:
        rules = load_rules(conn)
        lines, surcharges = mapped_lines(invoice, mappings), invoice.surcharges()
        match = match_invoice(header, lines, surcharges, order, receipts, bills, rules)
        if match.decision is not None:
            return Outcome(match.decision, why=match.risk_code or "exact match")
        required = required_rules(match, order, header.invoice_date, rules)
        evidence = find_evidence(
            conn, required, order.department, header.invoice_date, rewrite_with(provider)
        )
    result = evaluate_policy(match, order, header.invoice_date, rules, evidence.context)
    clauses = ", ".join(f"{clause.doc_id} {clause.clause_id}" for clause in evidence.clauses)
    why = f"variance {match.total_variance} by {clauses}"
    if result.required_role:
        why += f", needs {result.required_role}"
    return Outcome(result.decision, result.hitl_reason, why)


def _find_vendor(odoo: OdooClient, name: str) -> VendorProfile | None:
    try:
        return get_vendor_profile(odoo, name)
    except ToolFailure as failure:
        if failure.code != "VENDOR_NOT_FOUND":
            raise
        return None


def _find_order(odoo: OdooClient, po_number: str | None) -> PurchaseOrder | None:
    if po_number is None:
        return None
    try:
        return get_purchase_order(odoo, po_number)
    except ToolFailure as failure:
        if failure.code != "PO_NOT_FOUND":
            raise
        return None


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--no-cache", action="store_true", help="ask the model again")
    cache_dir = None if parser.parse_args().no_cache else CACHE
    cases = Manifest.model_validate_json((GOLDEN / "manifest.json").read_text("utf-8")).cases

    def run(case: Case) -> Outcome:
        provider = GeminiProvider(cache_dir=cache_dir)
        image = (GOLDEN / "images" / f"{case.case_id}.jpg").read_bytes()
        start = perf_counter()
        outcome = decide(image, provider, OdooClient.from_env())
        outcome.seconds, outcome.calls = perf_counter() - start, provider.calls
        return outcome

    right, cost = 0, Decimal(0)
    with ThreadPoolExecutor(3) as pool:
        for case, outcome in zip(cases, pool.map(run, cases), strict=True):
            expected = (case.decision, case.hitl_reason)
            ok = expected == (outcome.decision, outcome.hitl_reason)
            right += ok
            cost += sum((call.cost_usd for call in outcome.calls), Decimal(0))
            print(
                f"{'ok   ' if ok else 'WRONG'} {case.case_id}  {outcome.decision:18}  "
                f"{outcome.seconds:5.1f} s  {len(outcome.calls)} call(s)  {outcome.why}",
                flush=True,
            )
            if not ok:
                print(f"      expected {expected}, got {outcome.hitl_reason}")
    print(f"{right}/{len(cases)} decisions right, mean ${cost / len(cases):.5f} per invoice")


if __name__ == "__main__":
    main()
