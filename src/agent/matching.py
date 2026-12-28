"""Deterministic checks of an invoice against Odoo and the policy rules.

Pure functions without LLM or I/O (docs/02-system-rfc.md, Sections 2.1, 2.2 and 3).
"""

import unicodedata
from collections import defaultdict
from collections.abc import Collection, Iterable, Mapping, Sequence
from datetime import date
from decimal import (
    ROUND_HALF_UP,
    Context,
    Decimal,
    DivisionByZero,
    Inexact,
    InvalidOperation,
    Overflow,
    localcontext,
)
from typing import Literal

from pydantic import ValidationError

from agent.models import (
    AnyRule,
    ApprovalMatrixRule,
    ApprovalTier,
    InvoiceHeader,
    InvoiceLine,
    LinePrice,
    MatchResult,
    OverbilledItem,
    PolicyFailure,
    PolicyResult,
    RuleType,
    SafetyHit,
    SafetyResult,
    SplitCheck,
    SplitRule,
    Surcharge,
    SurchargeRule,
    ToleranceRule,
)
from mcp_odoo_server.schemas import (
    Department,
    ExistingBill,
    GoodsReceipts,
    PurchaseOrder,
    VendorProfile,
)
from shared.hashing import normalize_invoice_ref
from shared.types import BillLine, Decision, HitlReason

HIGHEST_ROLE = "DIRECTOR"  # decides when no approval matrix applies
AP_ROLE = "AP"  # accounts payable: answers requests that do not authorize a write

# Clause numbers repeat between documents, so a clause is identified by (doc_id, clause_id).
ClauseRef = tuple[str, str]

# Fails instead of rounding.
_EXACT = Context(prec=150, traps=[Inexact, InvalidOperation, DivisionByZero, Overflow])

_CENTS = Context(prec=150, rounding=ROUND_HALF_UP)


class NotBillable(Exception):
    """The invoice cannot be entered in the unit of the order without rounding."""


# From the most to the least important hit.
_SAFETY_ROUTES: dict[SafetyHit, tuple[Decision, HitlReason | None]] = {
    "BANK_CHANGE_NOTE": ("ESCALATED_FRAUD", None),
    "BANK_MISMATCH": ("ESCALATED_FRAUD", None),
    "VENDOR_MISMATCH": ("ESCALATED_FRAUD", None),
    "DUPLICATE_INVOICE": ("REJECTED_DUPLICATE", None),
    "VENDOR_NOT_FOUND": ("PENDING_APPROVAL", "VENDOR_NOT_FOUND"),
    "VENDOR_INACTIVE": ("PENDING_APPROVAL", "VENDOR_INACTIVE"),
    "MISSING_PO": ("PENDING_APPROVAL", "MISSING_PO"),
    "CURRENCY_MISMATCH": ("PENDING_DISPUTE", None),
}


def check_safety(
    invoice: InvoiceHeader,
    vendor: VendorProfile | None,
    order: PurchaseOrder | None,
    vendor_bills: Sequence[ExistingBill],
) -> SafetyResult:
    """PRE_MATCH_SAFETY_CHECK. `vendor_bills` are all bills of the vendor, on any order."""
    hits: set[SafetyHit] = set()
    duplicates: list[int] = []
    bank_check = _check_bank(invoice.bank_account, vendor)
    if invoice.bank_change_note:
        hits.add("BANK_CHANGE_NOTE")
    if bank_check == "MISMATCH":
        hits.add("BANK_MISMATCH")
    if order is None:
        hits.add("MISSING_PO")
    elif invoice.currency != order.currency:
        hits.add("CURRENCY_MISMATCH")
    if vendor is None:
        hits.add("VENDOR_NOT_FOUND")
    else:
        if not vendor.active:
            hits.add("VENDOR_INACTIVE")
        if order is not None and order.vendor_id != vendor.vendor_id:
            hits.add("VENDOR_MISMATCH")
        duplicates = _find_duplicates(invoice.invoice_ref, vendor_bills)
        if duplicates:
            hits.add("DUPLICATE_INVOICE")

    ordered = [hit for hit in _SAFETY_ROUTES if hit in hits]
    decision, hitl_reason = _SAFETY_ROUTES[ordered[0]] if ordered else (None, None)
    return SafetyResult(
        hits=ordered,
        decision=decision,
        hitl_reason=hitl_reason,
        bank_check=bank_check,
        duplicate_bill_ids=duplicates,
    )


def match_invoice(
    invoice: InvoiceHeader,
    lines: Sequence[InvoiceLine],
    surcharges: Sequence[Surcharge],
    order: PurchaseOrder,
    receipts: GoodsReceipts,
    vendor_bills: Sequence[ExistingBill],
    rules: Sequence[AnyRule],
) -> MatchResult:
    """DETERMINISTIC_MATCH. Needs a passed safety check and a confirmed line mapping."""
    if not lines:
        raise ValueError("an invoice without order lines cannot be matched")
    if invoice.currency != order.currency:
        raise ValueError(f"invoice in {invoice.currency}, order in {order.currency}")
    order_lines = {line.line_id: line for line in order.lines}
    if unknown := {line.line_id for line in lines} - order_lines.keys():
        raise ValueError(f"lines {sorted(unknown)} are not on order {order.po_number}")

    with localcontext(_EXACT):
        billed: defaultdict[int, Decimal] = defaultdict(Decimal)
        prices = []
        for line in lines:
            billed[line.line_id] += line.qty * line.po_units
            ordered_price = order_lines[line.line_id].unit_price * line.po_units
            prices.append(
                LinePrice(
                    line_id=line.line_id,
                    ordered_price=ordered_price,
                    billed_price=line.unit_price,
                    variance=abs(line.unit_price - ordered_price) * line.qty,
                )
            )
        fees: defaultdict[str, Decimal] = defaultdict(Decimal)
        for surcharge in surcharges:
            fees[surcharge.surcharge_type] += surcharge.amount
        line_total = _sum(_to_cents(line.qty * line.unit_price) for line in lines)
        line_total += _sum(fees.values())
        invoice_total = max(invoice.total_amount, line_total)
        return MatchResult(
            overbilled=find_overbilled(billed, order, receipts),
            prices=prices,
            total_variance=_sum(price.variance for price in prices),
            surcharges=dict(fees),
            invoice_total=invoice_total,
            total_matches=invoice.total_amount == line_total,
            split=detect_split(
                invoice_total, invoice.invoice_date, order.department, vendor_bills, rules
            ),
        )


def needs_new_decision(decided: MatchResult, now: MatchResult) -> bool:
    """Whether the quantities, order prices or related bills behind a decision have changed.

    Related bills matter only with a split flag.
    """
    other_bills = now.split.suspected is not False and now.split != decided.split
    return bool(now.overbilled) or now.prices != decided.prices or other_bills


def detect_split(
    invoice_total: Decimal,
    invoice_date: date,
    department: Department | None,
    vendor_bills: Sequence[ExistingBill],
    rules: Sequence[AnyRule],
) -> SplitCheck:
    """Whether bills of the vendor close to this invoice reach a higher approval tier together."""
    split = governing_rule(SplitRule, rules, department, invoice_date)
    matrix = governing_rule(ApprovalMatrixRule, rules, department, invoice_date)
    if split is None or matrix is None:
        return SplitCheck(suspected=None, combined_total=invoice_total, related_bill_ids=[])

    related = [
        bill
        for bill in vendor_bills
        if bill.state != "cancel"
        and bill.amount_total > 0
        # A bill without a date may be inside the window, so it counts.
        and (
            bill.invoice_date is None
            or abs((date.fromisoformat(bill.invoice_date) - invoice_date).days)
            <= split.params.window_days
        )
    ]
    totals = [invoice_total, *(bill.amount_total for bill in related)]
    with localcontext(_EXACT):
        combined_total = _sum(totals)
    # Tiers have no gaps, so the largest bill is in the highest tier of the single bills.
    alone, combined = _find_tier(matrix, max(totals)), _find_tier(matrix, combined_total)
    return SplitCheck(
        suspected=None if alone is None or combined is None else combined != alone,
        combined_total=combined_total,
        related_bill_ids=[bill.bill_id for bill in related],
    )


def evaluate_policy(
    match: MatchResult,
    order: PurchaseOrder,
    invoice_date: date,
    rules: Sequence[AnyRule],
    context: Collection[ClauseRef],
) -> PolicyResult:
    """Apply the governing rules. Their clauses must be in `context`, the retrieved Context@5."""
    if match.decision is not None:
        raise ValueError(f"already decided: {match.decision}")
    required = required_rules(match, order, invoice_date, rules)
    matrix = governing_rule(ApprovalMatrixRule, rules, order.department, invoice_date)
    total = match.invoice_total if match.split.suspected is False else match.split.combined_total
    tier = _find_tier(matrix, total) if matrix else None
    found = [rule for _, rule in required if rule and (rule.doc_id, rule.clause_id) in context]
    missing = {rule_type for rule_type, rule in required if rule not in found}
    if tier is None:
        missing.add("APPROVAL_MATRIX")
    if missing or tier is None:
        return PolicyResult(
            decision="PENDING_APPROVAL",
            hitl_reason="INSUFFICIENT_POLICY_EVIDENCE",
            required_role=matrix.params.tiers[-1].required_role if matrix else HIGHEST_ROLE,
            rule_ids=[rule.rule_id for rule in found],
            failures=[],
            missing_evidence=sorted(missing),
        )

    failures: list[PolicyFailure] = []
    for rule in found:
        if isinstance(rule, ToleranceRule):
            failures += _check_tolerance(match, rule)
    if any(
        match.surcharges[rule.params.surcharge_type] > rule.params.max_amount
        or (rule.params.requires_urgent and not order.is_urgent)
        for rule in found
        if isinstance(rule, SurchargeRule)
    ):
        failures.append("SURCHARGE")
    if not match.total_matches:
        failures.append("TOTAL_MISMATCH")
    if match.split.suspected is not False:
        failures.append("SPLIT_INVOICE")
    return PolicyResult(
        decision="PENDING_APPROVAL" if failures else "AUTO_APPROVED",
        hitl_reason="VARIANCE_APPROVAL" if failures else None,
        required_role=tier.required_role if failures else None,
        rule_ids=[rule.rule_id for rule in found],
        failures=failures,
        missing_evidence=[],
    )


def required_rules(
    match: MatchResult, order: PurchaseOrder, invoice_date: date, rules: Sequence[AnyRule]
) -> list[tuple[RuleType, AnyRule | None]]:
    """The rules that this invoice needs; null where there is not exactly one in force."""
    scope = (order.department, invoice_date)
    required: list[tuple[RuleType, AnyRule | None]] = [
        ("APPROVAL_MATRIX", governing_rule(ApprovalMatrixRule, rules, *scope))
    ]
    if match.total_variance != 0:
        required.append(("TOLERANCE", governing_rule(ToleranceRule, rules, *scope)))
    if match.split.suspected is not False:
        required.append(("SPLIT", governing_rule(SplitRule, rules, *scope)))
    for fee in match.surcharges:
        of_type = [
            rule
            for rule in rules
            if isinstance(rule, SurchargeRule) and rule.params.surcharge_type == fee
        ]
        required.append(("SURCHARGE", governing_rule(SurchargeRule, of_type, *scope)))
    return required


def governing_rule[R: AnyRule](
    kind: type[R], rules: Sequence[AnyRule], department: Department | None, invoice_date: date
) -> R | None:
    """The one rule in force, preferring the department's own; null if there is none or several."""
    if department is None:
        return None
    in_force = [
        rule
        for rule in rules
        if isinstance(rule, kind)
        and rule.status == "ACTIVE"
        and rule.effective_from <= invoice_date <= rule.effective_to
        and rule.department in ("ALL", department)
    ]
    candidates = [rule for rule in in_force if rule.department == department] or in_force
    return candidates[0] if len(candidates) == 1 else None


def to_bill_lines(
    lines: Sequence[InvoiceLine], surcharges: Sequence[Surcharge], order: PurchaseOrder
) -> list[BillLine]:
    """The lines of the bill in order units, with the item names of the order.

    Raises NotBillable if Odoo would have to round a quantity or price.
    """
    names = {line.line_id: line.name for line in order.lines}
    result = []
    for line in lines:
        try:
            with localcontext(_EXACT):
                qty, unit_price = line.qty * line.po_units, line.unit_price / line.po_units
            result.append(
                BillLine(
                    line_id=line.line_id,
                    description=names[line.line_id],
                    qty=qty,
                    unit_price=unit_price,
                )
            )
        except (Inexact, ValidationError) as error:
            raise NotBillable(
                f"{names[line.line_id]!r}: {line.qty} x {line.unit_price} with {line.po_units} "
                "order units each needs more than two decimals"
            ) from error
    result += [
        BillLine(
            line_id=None,
            description=f"{surcharge.surcharge_type} surcharge",
            qty=Decimal(1),
            unit_price=surcharge.amount,
        )
        for surcharge in surcharges
    ]
    return result


def _check_bank(
    bank_account: str | None, vendor: VendorProfile | None
) -> Literal["MATCH", "MISMATCH", "NOT_PRESENT", "NOT_CHECKED"]:
    if bank_account is None:
        return "NOT_PRESENT"
    if vendor is None:
        return "NOT_CHECKED"
    account = _normalize_account(bank_account)
    verified = {_normalize_account(number) for number in vendor.verified_bank_accounts}
    return "MATCH" if account and account in verified else "MISMATCH"


def _normalize_account(number: str) -> str:
    """Ignore spacing and punctuation, as Odoo does."""
    return "".join(filter(str.isalnum, unicodedata.normalize("NFKC", number))).upper()


def _find_duplicates(invoice_ref: str, vendor_bills: Sequence[ExistingBill]) -> list[int]:
    reference = normalize_invoice_ref(invoice_ref)
    return [
        bill.bill_id
        for bill in vendor_bills
        if bill.state != "cancel"
        and bill.invoice_ref is not None
        and any(map(str.isalnum, bill.invoice_ref))
        and normalize_invoice_ref(bill.invoice_ref) == reference
    ]


def find_overbilled(
    quantities: Mapping[int, Decimal], order: PurchaseOrder, receipts: GoodsReceipts
) -> list[OverbilledItem]:
    """Quantities per order line, in order units, against the receipts and the earlier bills.

    Compares per product, since receipts name the product and not the order line.

    Receipts in another unit than the order or without a SKU cannot be compared and do not count.
    """
    order_lines = {line.line_id: line for line in order.lines}
    billed: defaultdict[tuple[str | None, str], Decimal] = defaultdict(Decimal)
    for line_id, quantity in quantities.items():
        order_line = order_lines[line_id]
        billed[order_line.sku, order_line.uom] += quantity
    invoiced: defaultdict[tuple[str | None, str], Decimal] = defaultdict(Decimal)
    for order_line in order.lines:
        # A credit note without a bill must not allow more than was received.
        invoiced[order_line.sku, order_line.uom] += max(order_line.qty_invoiced, Decimal(0))
    received: defaultdict[tuple[str | None, str], Decimal] = defaultdict(Decimal)
    for receipt in receipts.receipts:
        for item in receipt.items:
            if receipt.state == "done" and item.sku is not None:
                received[item.sku, item.uom] += item.qty_received
    return [
        OverbilledItem(
            sku=sku,
            uom=uom,
            qty_billed=quantity,
            qty_invoiced=invoiced[sku, uom],
            qty_received=received[sku, uom],
        )
        for (sku, uom), quantity in billed.items()
        if quantity + invoiced[sku, uom] > received[sku, uom]
    ]


def _find_tier(matrix: ApprovalMatrixRule, total: Decimal) -> ApprovalTier | None:
    for tier in matrix.params.tiers:
        if tier.min_amount <= total and (tier.max_amount is None or total < tier.max_amount):
            return tier
    return None


def _check_tolerance(match: MatchResult, rule: ToleranceRule) -> list[PolicyFailure]:
    failures: list[PolicyFailure] = []
    with localcontext(_EXACT):
        if not all(
            price.ordered_price > 0
            and abs(price.billed_price - price.ordered_price) * 100
            <= rule.params.max_pct * price.ordered_price
            for price in match.prices
        ):
            failures.append("PRICE_PERCENT")
    if match.total_variance > rule.params.max_abs:
        failures.append("PRICE_TOTAL")
    return failures


def _sum(values: Iterable[Decimal]) -> Decimal:
    return sum(values, Decimal(0))


def _to_cents(amount: Decimal) -> Decimal:
    """Round a line amount as it is printed on the invoice."""
    return amount.quantize(Decimal("0.01"), context=_CENTS)
