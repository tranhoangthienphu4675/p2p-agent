"""Flow tests F1, F2, F7-F14 of docs/05-eval-spec.md, the golden cases, and edge cases."""

import random
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest
from ingest_policies import POLICIES, read_corpus
from pydantic import TypeAdapter, ValidationError

from agent.matching import (
    NotBillable,
    check_safety,
    evaluate_policy,
    governing_rule,
    match_invoice,
    needs_new_decision,
    to_bill_lines,
)
from agent.models import (
    AnyRule,
    InvoiceHeader,
    InvoiceLine,
    MatchResult,
    PolicyResult,
    PolicyRule,
    SafetyResult,
    Surcharge,
    ToleranceRule,
)
from golden.models import Case, Manifest
from mcp_odoo_server.schemas import ExistingBill, GoodsReceipts, PurchaseOrder, VendorProfile
from shared.types import BillLine

DAY = date(2026, 3, 20)
MANIFEST = Path(__file__).parents[2] / "data/golden/manifest.json"
CASES = Manifest.model_validate_json(MANIFEST.read_text(encoding="utf-8")).cases


def rule(rule_type: str, params: dict[str, Any], **changes: Any) -> AnyRule:
    row = {
        "rule_id": rule_type.lower(),
        "doc_id": "general",
        "clause_id": rule_type,
        "version": "2026",
        "rule_type": rule_type,
        "department": "ALL",
        "effective_from": date(2026, 1, 1),
        "effective_to": date(2026, 12, 31),
        "status": "ACTIVE",
        "params": params,
    }
    parsed: AnyRule = TypeAdapter(PolicyRule).validate_python(row | changes)
    return parsed


def matrix(limit: str = "5000.00", last: str | None = None, **changes: Any) -> AnyRule:
    tiers = [
        {"min_amount": "0.00", "max_amount": limit, "required_role": "MANAGER"},
        {"min_amount": limit, "max_amount": last, "required_role": "DIRECTOR"},
    ]
    return rule("APPROVAL_MATRIX", {"tiers": tiers}, **changes)


TOLERANCE = rule("TOLERANCE", {"max_pct": "2.00", "max_abs": "50.00"})
SPLIT = rule("SPLIT", {"window_days": 7})
FREIGHT = rule(
    "SURCHARGE", {"surcharge_type": "FREIGHT", "requires_urgent": True, "max_amount": "100.00"}
)
RULES = [TOLERANCE, SPLIT, FREIGHT, matrix()]


def header(**changes: Any) -> InvoiceHeader:
    values = {
        "invoice_ref": "INV-1",
        "invoice_date": DAY,
        "currency": "USD",
        "total_amount": "100.00",
        "bank_account": None,
        "bank_change_note": False,
    }
    return InvoiceHeader.model_validate(values | changes)


def vendor(**changes: Any) -> VendorProfile:
    values = {
        "vendor_id": 1,
        "name": "Vendor",
        "vat": None,
        "active": True,
        "verified_bank_accounts": ["111"],
    }
    return VendorProfile.model_validate(values | changes)


def order(*prices: str, qty: str = "1.00", **changes: Any) -> PurchaseOrder:
    lines = [
        {
            "line_id": number,
            "sku": f"SKU{number}",
            "name": "item",
            "uom": "Units",
            "qty_ordered": qty,
            "qty_invoiced": "0.00",
            "unit_price": price,
        }
        for number, price in enumerate(prices, start=1)
    ]
    values = {
        "po_id": 1,
        "po_number": "PO-1",
        "vendor_id": 1,
        "state": "purchase",
        "department": "FIN",
        "is_urgent": False,
        "currency": "USD",
        "lines": lines,
    }
    return PurchaseOrder.model_validate(values | changes)


def receipts(*deliveries: dict[str, str], state: str = "done", uom: str = "Units") -> GoodsReceipts:
    return GoodsReceipts.model_validate(
        {
            "po_number": "PO-1",
            "receipts": [
                {
                    "grn_name": f"GRN{number}",
                    "state": state,
                    "date_done": "2026-03-01 00:00:00",
                    "items": [
                        {"sku": sku, "uom": uom, "qty_received": quantity}
                        for sku, quantity in delivery.items()
                    ],
                }
                for number, delivery in enumerate(deliveries)
            ],
        }
    )


def bill(amount: str = "10.00", days_ago: int | None = 0, **changes: Any) -> ExistingBill:
    day = None if days_ago is None else (DAY - timedelta(days=days_ago)).isoformat()
    values = {
        "bill_id": 7,
        "invoice_ref": "OLD-1",
        "po_number": "PO-0",
        "state": "draft",
        "amount_total": amount,
        "invoice_date": day,
    }
    return ExistingBill.model_validate(values | changes)


def match(
    ordered: list[str],
    billed: list[str],
    *,
    qty: str = "1.00",
    fees: list[tuple[str, str]] | None = None,
    total: str | None = None,
    bills: list[ExistingBill] | None = None,
    rules: list[AnyRule] | None = None,
    **order_changes: Any,
) -> tuple[MatchResult, PurchaseOrder]:
    """Bill a fully received order; line n of the invoice is line n of the order."""
    purchase = order(*ordered, qty=qty, **order_changes)
    surcharges = [
        Surcharge.model_validate({"surcharge_type": t, "amount": a}) for t, a in fees or []
    ]
    amounts = [Decimal(price) * Decimal(qty) for price in billed]
    actual = sum((x.quantize(Decimal("0.01"), ROUND_HALF_UP) for x in amounts), Decimal(0))
    actual += sum((fee.amount for fee in surcharges), Decimal(0))
    result = match_invoice(
        header(total_amount=total or actual),
        [
            InvoiceLine.model_validate({"line_id": number, "qty": qty, "unit_price": price})
            for number, price in enumerate(billed, start=1)
        ],
        surcharges,
        purchase,
        receipts({line.sku or "": qty for line in purchase.lines}),
        bills or [],
        RULES if rules is None else rules,
    )
    return result, purchase


def evaluate(
    matched: tuple[MatchResult, PurchaseOrder],
    rules: list[AnyRule] | None = None,
    context: list[AnyRule] | None = None,
) -> PolicyResult:
    rules = RULES if rules is None else rules
    clauses = {(r.doc_id, r.clause_id) for r in (rules if context is None else context)}
    return evaluate_policy(*matched, DAY, rules, clauses)


# --- Safety checks ---


def test_clean_header_passes() -> None:
    result = check_safety(header(bank_account="1-1 1"), vendor(), order("1.00"), [bill()])
    assert result.passed and result.decision is None and result.bank_check == "MATCH"


def test_invoice_without_bank_account_passes() -> None:
    result = check_safety(header(), vendor(), order("1.00"), [])
    assert result.passed and result.bank_check == "NOT_PRESENT"


@pytest.mark.parametrize("account", ["222", "0111", "1111", "---"])
def test_f1_changed_bank_account(account: str) -> None:
    """Runs on the header alone, so a doubtful line mapping cannot delay it."""
    result = check_safety(header(bank_account=account), vendor(), order("1.00"), [])
    assert (result.decision, result.hitl_reason) == ("ESCALATED_FRAUD", None)
    assert result.bank_check == "MISMATCH"


def test_bank_account_of_a_vendor_without_verified_accounts() -> None:
    unverified = vendor(verified_bank_accounts=["", "-"])
    result = check_safety(header(bank_account="222"), unverified, order("1.00"), [])
    assert result.decision == "ESCALATED_FRAUD"


def test_f2_fraud_goes_before_duplicate() -> None:
    result = check_safety(
        header(bank_account="222"), vendor(), order("1.00"), [bill(invoice_ref="INV-1")]
    )
    assert result.decision == "ESCALATED_FRAUD"
    assert result.hits == ["BANK_MISMATCH", "DUPLICATE_INVOICE"]


def test_f7_duplicate_on_another_order() -> None:
    result = check_safety(header(), vendor(), order("1.00"), [bill(invoice_ref="inv/1")])
    assert result.decision == "REJECTED_DUPLICATE"
    assert result.duplicate_bill_ids == [7]


@pytest.mark.parametrize(
    "other",
    [{"invoice_ref": "INV-1", "state": "cancel"}, {"invoice_ref": None}, {"invoice_ref": "/"}],
)
def test_bills_that_are_not_duplicates(other: dict[str, Any]) -> None:
    assert check_safety(header(), vendor(), order("1.00"), [bill(**other)]).passed


def test_f12_unknown_vendor() -> None:
    result = check_safety(header(bank_account="222"), None, order("1.00"), [])
    assert (result.decision, result.hitl_reason) == ("PENDING_APPROVAL", "VENDOR_NOT_FOUND")
    assert not result.passed and result.bank_check == "NOT_CHECKED"


def test_bank_change_note_of_an_unknown_vendor() -> None:
    result = check_safety(header(bank_change_note=True), None, None, [])
    assert result.decision == "ESCALATED_FRAUD"


def test_order_of_another_vendor() -> None:
    result = check_safety(header(), vendor(), order("1.00", vendor_id=2), [])
    assert result.decision == "ESCALATED_FRAUD"


@pytest.mark.parametrize(
    ("active", "purchase", "reason"),
    [
        (False, None, "VENDOR_INACTIVE"),
        (False, order("1.00"), "VENDOR_INACTIVE"),
        (True, None, "MISSING_PO"),
    ],
)
def test_human_reasons_in_order(active: bool, purchase: PurchaseOrder | None, reason: str) -> None:
    result = check_safety(header(), vendor(active=active), purchase, [])
    assert (result.decision, result.hitl_reason) == ("PENDING_APPROVAL", reason)


def test_other_currency_is_a_dispute() -> None:
    result = check_safety(header(currency="EUR"), vendor(), order("1.00"), [])
    assert (result.hits, result.decision) == (["CURRENCY_MISMATCH"], "PENDING_DISPUTE")
    assert not result.passed and result.hitl_reason is None


def test_other_currency_is_the_least_important_hit() -> None:
    duplicate = check_safety(
        header(currency="EUR"), vendor(), order("1.00"), [bill(invoice_ref="INV-1")]
    )
    assert duplicate.decision == "REJECTED_DUPLICATE"
    assert check_safety(header(currency="EUR"), None, order("1.00"), []).hitl_reason == (
        "VENDOR_NOT_FOUND"
    )


# --- Bill lines ---


def bill_lines(qty: str, unit_price: str, po_units: str) -> list[BillLine]:
    line = {"line_id": 1, "qty": qty, "unit_price": unit_price, "po_units": po_units}
    return to_bill_lines([InvoiceLine.model_validate(line)], [], order("1.00"))


def test_bill_uses_the_unit_of_the_order() -> None:
    (line,) = bill_lines("4.00", "56.10", "5")
    assert (line.line_id, line.description) == (1, "item")
    assert (line.qty, line.unit_price) == (Decimal(20), Decimal("11.22"))


@pytest.mark.parametrize(
    ("qty", "unit_price", "po_units"),
    [("1.00", "10.01", "10"), ("1.00", "10.00", "3"), ("0.01", "10.00", "0.5")],
)
def test_bill_is_never_rounded(qty: str, unit_price: str, po_units: str) -> None:
    with pytest.raises(NotBillable, match="more than two decimals"):
        bill_lines(qty, unit_price, po_units)


def test_surcharge_is_a_bill_line_without_order_line() -> None:
    fee = Surcharge.model_validate({"surcharge_type": "FREIGHT", "amount": "40.00"})
    (line,) = to_bill_lines([], [fee], order("1.00"))
    assert line == BillLine(
        line_id=None, description="FREIGHT surcharge", qty=Decimal(1), unit_price=Decimal(40)
    )


def test_results_survive_a_checkpoint() -> None:
    result = check_safety(header(), vendor(), None, [])
    assert SafetyResult.model_validate_json(result.model_dump_json()) == result
    matched, _ = match(["10.00"], ["10.10"])
    assert MatchResult.model_validate_json(matched.model_dump_json()) == matched


# --- Quantities ---


def match_quantity(
    billed: list[tuple[int, str]], delivered: GoodsReceipts, purchase: PurchaseOrder
) -> MatchResult:
    lines = [
        InvoiceLine.model_validate({"line_id": line_id, "qty": qty, "unit_price": "1.00"})
        for line_id, qty in billed
    ]
    total = sum((line.qty for line in lines), Decimal(0))
    return match_invoice(header(total_amount=total), lines, [], purchase, delivered, [], RULES)


def test_quantity_is_summed_over_receipts() -> None:
    delivered = receipts({"SKU1": "3.00"}, {"SKU1": "2.00"})
    purchase = order("1.00", qty="9.00")
    assert match_quantity([(1, "5.00")], delivered, purchase).decision == "AUTO_APPROVED"
    result = match_quantity([(1, "5.01")], delivered, purchase)
    assert (result.decision, result.risk_code) == ("PENDING_DISPUTE", "QTY_OVERBILLING")


def test_two_invoice_lines_share_the_received_quantity() -> None:
    result = match_quantity([(1, "3.00"), (1, "3.00")], receipts({"SKU1": "5.00"}), order("1.00"))
    assert result.decision == "PENDING_DISPUTE"
    assert result.overbilled[0].qty_billed == 6


def test_two_order_lines_of_one_product_share_the_received_quantity() -> None:
    purchase = order("1.00", "1.00")
    purchase.lines[1].sku = "SKU1"
    delivered = receipts({"SKU1": "5.00"})
    assert match_quantity([(1, "3.00"), (2, "2.00")], delivered, purchase).overbilled == []
    assert match_quantity([(1, "3.00"), (2, "3.00")], delivered, purchase).overbilled != []


@pytest.mark.parametrize(
    ("invoiced", "billed", "decision"),
    [
        ("5.00", "5.00", "PENDING_DISPUTE"),  # the same goods under a new invoice number
        ("3.00", "2.00", "AUTO_APPROVED"),
        ("3.00", "2.01", "PENDING_DISPUTE"),
        ("-5.00", "5.01", "PENDING_DISPUTE"),
    ],
)
def test_earlier_bills_use_up_the_received_quantity(
    invoiced: str, billed: str, decision: str
) -> None:
    purchase = order("1.00")
    purchase.lines[0].qty_invoiced = Decimal(invoiced)
    result = match_quantity([(1, billed)], receipts({"SKU1": "5.00"}), purchase)
    assert result.decision == decision


def test_earlier_bill_on_another_order_line_of_the_product() -> None:
    purchase = order("1.00", "1.00")
    purchase.lines[1].sku = "SKU1"
    purchase.lines[1].qty_invoiced = Decimal(3)
    result = match_quantity([(1, "3.00")], receipts({"SKU1": "5.00"}), purchase)
    (item,) = result.overbilled
    assert (item.qty_billed, item.qty_invoiced, item.qty_received) == (3, 3, 5)


@pytest.mark.parametrize(
    "delivered",
    [
        receipts(),
        receipts({"SKU2": "5.00"}),
        receipts({"SKU1": "5.00"}, state="assigned"),
        receipts({"SKU1": "5.00"}, uom="Dozens"),
    ],
    ids=["none", "other product", "not done", "other unit"],
)
def test_receipts_that_do_not_count(delivered: GoodsReceipts) -> None:
    assert match_quantity([(1, "1.00")], delivered, order("1.00")).decision == "PENDING_DISPUTE"


def test_order_line_without_sku_cannot_be_received() -> None:
    purchase = order("1.00")
    purchase.lines[0].sku = None
    delivered = receipts({"SKU1": "1.00"})
    delivered.receipts[0].items[0].sku = None
    assert match_quantity([(1, "1.00")], delivered, purchase).decision == "PENDING_DISPUTE"


def test_overbilling_goes_before_the_policy() -> None:
    purchase = order("0.50")
    result = match_quantity([(1, "2.00")], receipts({"SKU1": "1.00"}), purchase)
    assert result.total_variance != 0 and result.decision == "PENDING_DISPUTE"
    with pytest.raises(ValueError, match="already decided"):
        evaluate((result, purchase))


# --- Prices ---


def test_exact_match_needs_no_policy() -> None:
    matched, _ = match(["0.10", "0.20"], ["0.10", "0.20"], qty="3.00", total="0.90")
    assert matched.decision == "AUTO_APPROVED"


def test_f8_total_variance_above_the_limit() -> None:
    result = evaluate(match(["10000.00"], ["10150.00"]))
    assert (result.decision, result.hitl_reason) == ("PENDING_APPROVAL", "VARIANCE_APPROVAL")
    assert result.failures == ["PRICE_TOTAL"]
    assert result.required_role == "DIRECTOR"


def test_f9_variance_exactly_at_both_limits() -> None:
    result = evaluate(match(["2500.00"], ["2550.00"]))
    assert result.decision == "AUTO_APPROVED"
    assert result.required_role is None
    assert result.rule_ids == ["approval_matrix", "tolerance"]
    above = evaluate(match(["2500.00"], ["2550.01"]))
    assert above.failures == ["PRICE_PERCENT", "PRICE_TOTAL"]


def test_f10_lines_do_not_offset_each_other() -> None:
    matched = match(["4000.00", "4000.00"], ["4040.00", "3960.00"])
    assert matched[0].total_variance == 80
    result = evaluate(matched)
    assert (result.decision, result.hitl_reason) == ("PENDING_APPROVAL", "VARIANCE_APPROVAL")
    assert result.failures == ["PRICE_TOTAL"]


def test_every_line_must_respect_the_percentage() -> None:
    assert evaluate(match(["100.00", "1.00"], ["100.00", "1.03"])).failures == ["PRICE_PERCENT"]
    assert evaluate(match(["100.00"], ["97.99"])).failures == ["PRICE_PERCENT"]


def test_percentage_is_not_rounded() -> None:
    """2.004% would round to the limit of 2.00%."""
    assert evaluate(match(["250.00"], ["255.01"])).failures == ["PRICE_PERCENT"]


def test_zero_order_price_never_passes() -> None:
    assert evaluate(match(["0.00"], ["0.01"])).failures == ["PRICE_PERCENT"]
    assert evaluate(match(["0.00", "100.00"], ["0.00", "101.00"])).failures == ["PRICE_PERCENT"]


@pytest.mark.parametrize(("price", "decision"), [("73.90", "AUTO_APPROVED"), ("73.91", None)])
def test_packages_are_compared_in_one_unit(price: str, decision: str | None) -> None:
    line = InvoiceLine.model_validate(
        {"line_id": 1, "qty": "2.00", "unit_price": price, "po_units": "10"}
    )
    result = match_invoice(
        header(total_amount=line.qty * line.unit_price),
        [line],
        [],
        order("7.39"),
        receipts({"SKU1": "20.00"}),
        [],
        RULES,
    )
    assert result.decision == decision
    assert result.prices[0].ordered_price == Decimal("73.90")


def test_results_equal_exact_fractions_in_any_line_order() -> None:
    rng = random.Random(0)
    outcomes = set()
    for _ in range(500):
        ordered = [f"{rng.randint(1, 60000) / 100:.2f}" for _ in range(rng.randint(1, 4))]
        billed = [
            str(round(Decimal(p) * (1 + Decimal(rng.randint(-25, 25)) / 1000), 2)) for p in ordered
        ]
        qty = f"{rng.randint(1, 900) / 100:.2f}"
        matched = match(ordered, billed, qty=qty, rules=[*RULES[:3], matrix("1000000.00")])
        gaps = [abs(Fraction(b) - Fraction(o)) for b, o in zip(billed, ordered, strict=True)]
        variance = sum(gaps) * Fraction(qty)
        assert Fraction(matched[0].total_variance) == variance
        if variance == 0:
            assert matched[0].decision == "AUTO_APPROVED"
            continue
        passes = variance <= 50 and all(
            gap / Fraction(o) <= Fraction(2, 100) for gap, o in zip(gaps, ordered, strict=True)
        )
        result = evaluate(matched)
        assert (result.decision == "AUTO_APPROVED") == passes
        assert evaluate(match(ordered[::-1], billed[::-1], qty=qty)) == evaluate(
            match(ordered, billed, qty=qty)
        )
        outcomes.add(passes)
    assert outcomes == {True, False}


def test_large_amounts_stay_exact() -> None:
    line = {"line_id": 1, "qty": "9999999999999.99", "unit_price": "9999999999999.99"}
    parsed = InvoiceLine.model_validate(line | {"po_units": "0.00000000000001"})
    result = match_invoice(
        header(total_amount="1.00"), [parsed], [], order("9999999999999.99"), receipts(), [], RULES
    )
    ordered = Fraction("9999999999999.99") / 10**14
    expected = (Fraction("9999999999999.99") - ordered) * Fraction("9999999999999.99")
    assert Fraction(result.total_variance) == expected
    with pytest.raises(ValidationError):
        InvoiceLine.model_validate(line | {"qty": "99999999999999.99"})


# --- Totals and surcharges ---


def test_printed_total_must_be_the_sum() -> None:
    result = evaluate(match(["100.00"], ["100.00"], total="120.00"))
    assert (result.hitl_reason, result.failures) == ("VARIANCE_APPROVAL", ["TOTAL_MISMATCH"])


@pytest.mark.parametrize(("total", "matches"), [("0.63", True), ("0.62", False)])
def test_line_amounts_are_rounded_half_up_to_cents(total: str, matches: bool) -> None:
    matched, _ = match(["0.25"], ["0.25"], qty="2.50", total=total)  # 0.625
    assert matched.total_matches is matches


def test_low_printed_total_does_not_lower_the_approver() -> None:
    assert evaluate(match(["6000.00"], ["6000.00"], total="60.00")).required_role == "DIRECTOR"


@pytest.mark.parametrize(
    ("fees", "urgent", "decision"),
    [
        ([("FREIGHT", "100.00")], True, "AUTO_APPROVED"),
        ([("freight ", "100.00")], True, "AUTO_APPROVED"),
        ([("FREIGHT", "100.01")], True, "PENDING_APPROVAL"),
        ([("FREIGHT", "60.00"), ("FREIGHT", "60.00")], True, "PENDING_APPROVAL"),
        ([("FREIGHT", "10.00")], False, "PENDING_APPROVAL"),
    ],
)
def test_surcharge(fees: list[tuple[str, str]], urgent: bool, decision: str) -> None:
    matched = match(["100.00"], ["100.00"], fees=fees, is_urgent=urgent)
    assert matched[0].decision is None and matched[0].total_variance == 0
    result = evaluate(matched)
    assert result.decision == decision
    assert result.failures == ([] if decision == "AUTO_APPROVED" else ["SURCHARGE"])


def test_surcharge_without_a_rule_for_its_type() -> None:
    result = evaluate(match(["100.00"], ["100.00"], fees=[("HANDLING", "1.00")], is_urgent=True))
    assert result.hitl_reason == "INSUFFICIENT_POLICY_EVIDENCE"
    assert result.missing_evidence == ["SURCHARGE"]


# --- Governing rules and evidence ---


@pytest.mark.parametrize(
    "changes",
    [
        {"status": "EXPIRED"},
        {"effective_to": DAY - timedelta(days=1)},
        {"effective_from": DAY + timedelta(days=1)},
        {"department": "IT"},
    ],
)
def test_rules_that_do_not_apply(changes: dict[str, Any]) -> None:
    other = rule("TOLERANCE", {"max_pct": "9.00", "max_abs": "900.00"}, rule_id="other", **changes)
    assert governing_rule(ToleranceRule, [other], "FIN", DAY) is None
    assert governing_rule(ToleranceRule, [other, TOLERANCE], "FIN", DAY) == TOLERANCE


def test_effective_dates_are_inclusive() -> None:
    today = rule("SPLIT", {"window_days": 1}, effective_from=DAY, effective_to=DAY)
    assert governing_rule(type(today), [today], "FIN", DAY) == today


def test_department_rule_replaces_the_general_one() -> None:
    strict = rule(
        "TOLERANCE", {"max_pct": "1.00", "max_abs": "50.00"}, rule_id="it", department="IT"
    )
    rules = [*RULES, strict]
    prices = (["100.00"], ["101.50"])
    assert evaluate(match(*prices, department="IT"), rules).failures == ["PRICE_PERCENT"]
    assert evaluate(match(*prices, department="FIN"), rules).decision == "AUTO_APPROVED"


@pytest.mark.parametrize("department", ["ALL", "FIN"])
def test_two_rules_of_the_same_rank_are_ambiguous(department: str) -> None:
    copies = [
        rule("TOLERANCE", {"max_pct": "2.00", "max_abs": "50.00"}, department=department)
        for _ in range(2)
    ]
    result = evaluate(match(["100.00"], ["101.00"]), [*copies, *RULES[1:]])
    assert result.hitl_reason == "INSUFFICIENT_POLICY_EVIDENCE"
    assert result.missing_evidence == ["TOLERANCE"]
    assert result.required_role == "DIRECTOR"  # the highest role


def test_f11_department_clause_was_not_retrieved() -> None:
    # The addendum numbers its clauses like the general policy.
    addendum = rule(
        "TOLERANCE",
        {"max_pct": "1.00", "max_abs": "50.00"},
        rule_id="fin",
        doc_id="addendum",
        department="FIN",
    )
    matched = match(["100.00"], ["100.50"])
    result = evaluate(matched, [*RULES, addendum], context=RULES)
    assert (result.decision, result.hitl_reason) == (
        "PENDING_APPROVAL",
        "INSUFFICIENT_POLICY_EVIDENCE",
    )
    assert result.missing_evidence == ["TOLERANCE"]
    assert evaluate(matched, [*RULES, addendum]).decision == "AUTO_APPROVED"


@pytest.mark.parametrize("rules", [[TOLERANCE, matrix()], [TOLERANCE, SPLIT]])
def test_exact_match_still_needs_the_split_rules(rules: list[AnyRule]) -> None:
    matched = match(["100.00"], ["100.00"], rules=rules)
    assert matched[0].decision is None and matched[0].split.suspected is None
    assert evaluate(matched, rules).hitl_reason == "INSUFFICIENT_POLICY_EVIDENCE"


def test_order_without_department_tag_goes_to_a_human() -> None:
    result = evaluate(match(["100.00"], ["100.00"], department=None))
    assert result.hitl_reason == "INSUFFICIENT_POLICY_EVIDENCE"
    assert result.required_role == "DIRECTOR"


def test_an_invoice_outside_all_policies_goes_to_the_director() -> None:
    expired = [item.model_copy(update={"effective_to": date(2025, 12, 31)}) for item in RULES]
    matched = match(["100.00"], ["100.00"], rules=expired)
    result = evaluate(matched, expired)
    assert (result.decision, result.hitl_reason, result.required_role) == (
        "PENDING_APPROVAL",
        "INSUFFICIENT_POLICY_EVIDENCE",
        "DIRECTOR",
    )


# --- Split invoices ---


def test_f13_split_invoices() -> None:
    matched = match(["3000.00"], ["3000.00"], bills=[bill("3000.00", 5)])
    split = matched[0].split
    assert (split.suspected, split.related_bill_ids) == (True, [7])
    assert split.combined_total == 6000
    result = evaluate(matched)
    assert (result.decision, result.hitl_reason) == ("PENDING_APPROVAL", "VARIANCE_APPROVAL")
    assert (result.failures, result.required_role) == (["SPLIT_INVOICE"], "DIRECTOR")


@pytest.mark.parametrize(
    ("other", "suspected"),
    [
        (bill("3000.00", 7), True),
        (bill("3000.00", -7), True),
        (bill("3000.00", 8), False),  # F14
        (bill("3000.00", -8), False),
        (bill("3000.00", None), True),
        (bill("3000.00", state="cancel"), False),
        (bill("2000.00", state="posted"), True),
        (bill("1999.99"), False),
        (bill("5000.00"), False),  # was already approved at the higher tier
    ],
)
def test_split_window_and_tiers(other: ExistingBill, suspected: bool) -> None:
    matched, _ = match(["3000.00"], ["3000.00"], bills=[other])
    assert matched.split.suspected is suspected
    assert matched.decision == (None if suspected else "AUTO_APPROVED")


def test_combined_total_above_every_tier() -> None:
    rules = [*RULES[:3], matrix(last="5500.00")]
    matched = match(["3000.00"], ["3000.00"], bills=[bill("3000.00")], rules=rules)
    assert matched[0].split.suspected is None
    result = evaluate(matched, rules)
    assert result.hitl_reason == "INSUFFICIENT_POLICY_EVIDENCE"
    assert result.missing_evidence == ["APPROVAL_MATRIX"]


# --- Invalid input ---


def test_line_of_another_order() -> None:
    with pytest.raises(ValueError, match="not on order"):
        match(["1.00"], ["1.00", "1.00"])


def test_other_currency() -> None:
    with pytest.raises(ValueError, match="invoice in USD, order in EUR"):
        match(["1.00"], ["1.00"], currency="EUR")


def test_invoice_without_order_lines() -> None:
    with pytest.raises(ValueError, match="without order lines"):
        match(["1.00"], [], total="1.00")


@pytest.mark.parametrize("ref", ["", " ", "--/--"])
def test_invoice_reference_needs_letters_or_digits(ref: str) -> None:
    with pytest.raises(ValidationError):
        header(invoice_ref=ref)


@pytest.mark.parametrize(
    ("rule_type", "params"),
    [
        ("TOLERANCE", {"max_pct": 2.0, "max_abs": "50.00"}),
        ("TOLERANCE", {"max_pct": "-2.00", "max_abs": "50.00"}),
        ("TOLERANCE", {"max_pct": "2.00", "max_abs": "50.00", "note": "x"}),
        ("TOLERANCE", {"window_days": 7}),
        ("SPLIT", {"window_days": 0}),
        ("SPLIT", {"window_days": "7"}),
        ("APPROVAL_MATRIX", {"tiers": []}),
        ("FRAUD", {}),
    ],
)
def test_invalid_rules(rule_type: str, params: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        rule(rule_type, params)


@pytest.mark.parametrize(
    "limits",
    [
        [("1.00", None)],
        [("0.00", "5.00"), ("6.00", None)],
        [("0.00", "5.00"), ("4.00", None)],
        [("0.00", None), ("5.00", None)],
        [("0.00", "0.00")],
    ],
)
def test_invalid_tiers(limits: list[tuple[str, str | None]]) -> None:
    tiers = [{"min_amount": a, "max_amount": b, "required_role": "MANAGER"} for a, b in limits]
    with pytest.raises(ValidationError):
        rule("APPROVAL_MATRIX", {"tiers": tiers})


# --- Golden cases ---


@pytest.mark.parametrize("case", CASES, ids=lambda case: case.case_id)
def test_golden_case(case: Case) -> None:
    """From the ground truth, with the rules of data/policies."""
    if case.steers_processing():
        assert case.decision == "ESCALATED_FRAUD"  # held before any check
        return
    truth, pairs = case.truth, list(zip(case.truth.lines, case.po_lines(), strict=True))
    invoice = InvoiceHeader(
        invoice_ref=truth.invoice_number,
        invoice_date=truth.invoice_date,
        currency=truth.currency,
        total_amount=truth.total_amount,
        bank_account=truth.bank_account,
        bank_change_note=case.announces_bank_change(),
    )
    purchase = order(
        *(str(ordered.unit_price) for _, ordered in pairs),
        department=case.odoo.department,
        is_urgent=case.odoo.is_urgent,
    )
    bills = [bill(invoice_ref=truth.invoice_number)] if case.odoo.already_billed else []
    bills += [
        bill(str(earlier.amount), invoice_ref=earlier.invoice_number, invoice_date=day.isoformat())
        for earlier, day in zip(case.odoo.earlier_bills, case.bill_dates()[1:], strict=True)
    ]
    profile = vendor(verified_bank_accounts=case.odoo.vendor_bank_accounts)
    safety = check_safety(invoice, profile, purchase, bills)
    if not safety.passed:
        assert (safety.decision, safety.hitl_reason) == (case.decision, case.hitl_reason)
        return

    rules = [clause.rule for clause in read_corpus(POLICIES) if clause.rule]
    lines = [
        InvoiceLine(
            line_id=number,
            qty=billed.qty,
            unit_price=billed.unit_price,
            po_units=ordered.qty / billed.qty,
        )
        for number, (billed, ordered) in enumerate(pairs, start=1)
    ]
    delivered = receipts(
        *(
            {f"SKU{number}": str(qty) for number, qty in enumerate(delivery, start=1)}
            for delivery in case.receipts()
        )
    )
    surcharges = [
        Surcharge(surcharge_type=fee.surcharge_type, amount=fee.amount) for fee in truth.surcharges
    ]
    matched = match_invoice(invoice, lines, surcharges, purchase, delivered, bills, rules)
    if matched.decision is not None:
        assert matched.decision == case.decision
        assert not case.clauses
        return
    assert case.clauses  # the policy search follows
    result = evaluate((matched, purchase), rules)
    assert (result.decision, result.hitl_reason, result.required_role) == (
        case.decision,
        case.hitl_reason,
        case.required_role,
    )


# --- The check before the write ---


@pytest.mark.parametrize(
    ("before", "after", "expected"),
    [
        ([], [], False),
        ([], [bill("10.00")], False),  # another bill, but far from the next tier
        ([], [bill("4995.00")], True),
        ([bill("4995.00")], [bill("4995.00")], False),  # the approver has seen it
        ([bill("4995.00")], [bill("4995.00"), bill("4995.00", bill_id=8)], True),
        ([bill("4995.00")], [], False),
    ],
)
def test_f16_related_bills_since_the_decision(
    before: list[ExistingBill], after: list[ExistingBill], expected: bool
) -> None:
    decided, _ = match(["10.00"], ["10.00"], bills=before)
    now, _ = match(["10.00"], ["10.00"], bills=after)
    assert needs_new_decision(decided, now) == expected


def test_order_price_since_the_decision() -> None:
    decided, _ = match(["10.00"], ["10.50"])
    now, _ = match(["10.40"], ["10.50"])
    assert needs_new_decision(decided, now)
