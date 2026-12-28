"""The policy documents and their format (docs/03-contracts-mcp.md, Section 4.1)."""

from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from ingest_policies import POLICIES, Clause, parse_document, read_corpus

from agent.matching import governing_rule
from agent.models import AnyRule, ApprovalMatrixRule, SplitRule, SurchargeRule, ToleranceRule
from mcp_odoo_server.schemas import Department

DAY = date(2026, 3, 20)
DOCUMENT = """\
---
doc_id: DOC
title: Test Policy
version: "2026"
department: ALL
status: ACTIVE
effective_from: 2026-01-01
effective_to: 2026-12-31
---

# Test Policy

## 1. Limits

### 1.1 Tolerance

At most 2.00% and $1,050.00, see clause 4.1.

```yaml
rule_id: DOC-TOLERANCE
rule_type: TOLERANCE
params:
  max_pct: "2.00"
  max_abs: "1050.00"
```

### 1.2 Bank accounts

Call the vendor.

```yaml
policy_type: FRAUD
```

### 1.3 Records

Keep them.
"""


@pytest.fixture(scope="module")
def corpus() -> list[Clause]:
    return read_corpus(POLICIES)


# --- The real documents ---


def test_corpus_has_two_expired_and_three_active_documents(corpus: list[Clause]) -> None:
    documents = {clause.document.doc_id: clause.document for clause in corpus}
    assert {doc_id: (doc.department, doc.status) for doc_id, doc in documents.items()} == {
        "GEN-2024": ("ALL", "EXPIRED"),
        "GEN-2025": ("ALL", "EXPIRED"),
        "GEN-2026": ("ALL", "ACTIVE"),
        "IT-2026": ("IT", "ACTIVE"),
        "PROD-2026": ("PROD", "ACTIVE"),
    }


@pytest.mark.parametrize(
    ("department", "tolerance", "freight"),
    [
        ("FIN", ("GEN-2026", "2.00", "50.00"), ("GEN-2026", "100.00")),
        ("IT", ("IT-2026", "1.00", "25.00"), ("GEN-2026", "100.00")),
        ("PROD", ("GEN-2026", "2.00", "50.00"), ("PROD-2026", "50.00")),
    ],
)
def test_each_department_has_exactly_one_rule_of_each_type(
    corpus: list[Clause],
    department: Department,
    tolerance: tuple[str, str, str],
    freight: tuple[str, str],
) -> None:
    rules: list[AnyRule] = [clause.rule for clause in corpus if clause.rule]
    limits = governing_rule(ToleranceRule, rules, department, DAY)
    assert limits is not None
    assert (limits.doc_id, limits.params.max_pct, limits.params.max_abs) == (
        tolerance[0],
        Decimal(tolerance[1]),
        Decimal(tolerance[2]),
    )
    fee = governing_rule(SurchargeRule, rules, department, DAY)
    assert fee is not None
    assert (fee.doc_id, fee.params.max_amount) == (freight[0], Decimal(freight[1]))
    assert fee.params.requires_urgent

    matrix = governing_rule(ApprovalMatrixRule, rules, department, DAY)
    assert matrix is not None
    assert [(tier.max_amount, tier.required_role) for tier in matrix.params.tiers] == [
        (Decimal("1000.00"), "MANAGER"),
        (None, "DIRECTOR"),
    ]
    split = governing_rule(SplitRule, rules, department, DAY)
    assert split is not None
    assert split.params.window_days == 7


def test_approval_table_stays_whole_and_without_its_rule_block(corpus: list[Clause]) -> None:
    (clause,) = [clause for clause in corpus if clause.chunk_id == "GEN-2026:4.1"]
    rows = [line for line in clause.content.splitlines() if line.startswith("|")]
    assert len(rows) == 4
    assert clause.section == "4. Approval"
    assert not any("rule_id" in clause.content or "```" in clause.content for clause in corpus)


# --- The format ---


def test_parse_document() -> None:
    tolerance, fraud, records = parse_document(DOCUMENT)
    assert tolerance.chunk_id == "DOC:1.1"
    assert tolerance.section == "1. Limits"
    assert tolerance.content == "Tolerance\n\nAt most 2.00% and $1,050.00, see clause 4.1."
    assert isinstance(tolerance.rule, ToleranceRule)
    assert (tolerance.rule.clause_id, tolerance.rule.version) == ("1.1", "2026")
    assert tolerance.rule.params.max_abs == Decimal("1050.00")
    assert (fraud.policy_type, fraud.rule) == ("FRAUD", None)
    assert (records.policy_type, records.rule) == (None, None)


@pytest.mark.parametrize(
    ("old", "new", "message"),
    [
        ('max_pct: "2.00"', 'max_pct: "3.00"', "not in the text of the clause: 3.00"),
        ('max_pct: "2.00"', 'max_pct: "4.1"', "not in the text of the clause: 4.1"),
        ('max_pct: "2.00"', "max_pct: 2.00", "money must be a decimal string"),
        ('max_pct: "2.00"', 'max_pct: "2.00"\n  extra: 1', "Extra inputs"),
        ("rule_type: TOLERANCE", "rule_type: TOLERANCE\nstatus: EXPIRED", "Extra inputs"),
        ("rule_type: TOLERANCE", "rule_type: FRAUD", "rule_type"),
        ("policy_type: FRAUD", "policy_type: SPLIT", "policy_type"),
        ("policy_type: FRAUD\n```", "policy_type: FRAUD", "closed yaml block"),
        ("### 1.2 Bank accounts", "", "at most one closed yaml block"),
        ("### 1.3 Records", "###1.3 Records", "contains a heading"),
        ("### 1.3 Records", "### Records", "clause heading"),
        ("Keep them.", "", "needs text"),
        ("## 1. Limits\n", "## 1. Limits\n\nLost text.\n", "text outside a clause: 'Lost text.'"),
        ("# Test Policy", "# Another Policy", "text outside a clause"),
        ("status: ACTIVE", "status: DRAFT", "status"),
        ("effective_to: 2026-12-31", "effective_to: 2025-12-31", "effective_from is after"),
    ],
)
def test_invalid_document(old: str, new: str, message: str) -> None:
    assert DOCUMENT.count(old) == 1
    with pytest.raises(ValueError, match=message):
        parse_document(DOCUMENT.replace(old, new))


def test_gap_between_approval_tiers() -> None:
    text = (POLICIES / "general-2026.md").read_text(encoding="utf-8")
    broken = text.replace('- min_amount: "1000.00"', '- min_amount: "1000.01"')
    assert broken != text
    with pytest.raises(ValueError, match="without gaps"):
        parse_document(broken)


@pytest.mark.parametrize(
    ("second", "message"),
    [
        (DOCUMENT, "used more than once: DOC:1.1, DOC:1.2, DOC:1.3"),
        (DOCUMENT.replace("doc_id: DOC", "doc_id: OTHER"), "used more than once: DOC-TOLERANCE"),
        (DOCUMENT.replace("policy_type: FRAUD", "policy_type: ["), "b.md: "),
        (DOCUMENT.replace("status: ACTIVE\n", ""), "b.md: "),
    ],
)
def test_invalid_corpus(tmp_path: Path, second: str, message: str) -> None:
    (tmp_path / "a.md").write_text(DOCUMENT, encoding="utf-8")
    (tmp_path / "b.md").write_text(second, encoding="utf-8")
    with pytest.raises(ValueError, match=message):
        read_corpus(tmp_path)


def test_empty_folder_does_not_empty_the_database(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="no policy documents"):
        read_corpus(tmp_path)
