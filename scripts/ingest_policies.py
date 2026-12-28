"""Load data/policies into agent_db: the clauses to search and the rules to calculate with.

The format of the documents is in docs/03-contracts-mcp.md, Section 4.1. Every file is checked
before the database is touched, and the old content is replaced in one transaction.

Run with: uv run --env-file .env python scripts/ingest_policies.py
"""

import os
import re
from collections import Counter
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal, Self

import psycopg
import yaml
from psycopg.types.json import Jsonb
from pydantic import TypeAdapter, model_validator

from agent.models import AnyRule, PolicyRule, RuleType, Text
from agent.rag import embed_clauses
from mcp_odoo_server.schemas import Department
from shared.types import ContractModel

POLICIES = Path(__file__).parents[1] / "data/policies"

_BLOCK = re.compile(r"^```yaml\n(.*?)^```$", re.M | re.S)
# Not the 4.1 of "clause 4.1", which is a reference and not an amount.
_NUMBER = re.compile(r"(?<!clause )(?<![\w.,])\d[\d,]*(?:\.\d+)?")
_RULE: TypeAdapter[AnyRule] = TypeAdapter(PolicyRule)


class Document(ContractModel):
    """The front matter. It applies to every clause of the file."""

    doc_id: Text
    title: Text
    version: Text
    department: Literal["ALL"] | Department
    status: Literal["ACTIVE", "EXPIRED"]
    effective_from: date
    effective_to: date

    @model_validator(mode="after")
    def _check_dates(self) -> Self:
        if self.effective_from > self.effective_to:
            raise ValueError("effective_from is after effective_to")
        return self


class RuleBlock(ContractModel):
    rule_id: Text
    rule_type: RuleType
    params: dict[str, Any]


class FraudBlock(ContractModel):
    policy_type: Literal["FRAUD"]


@dataclass(frozen=True)
class Clause:
    document: Document
    section: str
    clause_id: str
    content: str  # name and text, without the rule block
    policy_type: RuleType | Literal["FRAUD"] | None
    rule: AnyRule | None

    @property
    def chunk_id(self) -> str:
        return f"{self.document.doc_id}:{self.clause_id}"


def main() -> None:
    clauses = read_corpus(POLICIES)
    embeddings = embed_clauses([clause.content for clause in clauses])
    with psycopg.connect(os.environ["AGENT_DB_URL"]) as conn:
        store(conn, clauses, embeddings)
    counts = Counter(clause.document.doc_id for clause in clauses)
    rules = Counter(clause.document.doc_id for clause in clauses if clause.rule)
    for doc_id, count in counts.items():
        print(f"{doc_id}: {count} clauses, {rules[doc_id]} rules")


def read_corpus(folder: Path) -> list[Clause]:
    clauses: list[Clause] = []
    for path in sorted(folder.glob("*.md")):
        try:
            clauses += parse_document(path.read_text(encoding="utf-8"))
        except (ValueError, yaml.YAMLError) as error:
            raise ValueError(f"{path.name}: {error}") from error
    if not clauses:
        raise ValueError(f"no policy documents in {folder}")
    _check_unique([clause.chunk_id for clause in clauses])
    _check_unique([clause.rule.rule_id for clause in clauses if clause.rule])
    return clauses


def parse_document(text: str) -> list[Clause]:
    before, front_matter, body = text.split("---\n", 2)
    document = Document.model_validate(yaml.safe_load(front_matter))
    title, *sections = re.split(r"^## ", body, flags=re.M)
    clauses = []
    for section in sections:
        name, *parts = re.split(r"^### ", section, flags=re.M)
        _check_no_text(name.partition("\n")[2])
        clauses += [_parse_clause(document, name.strip(), part) for part in parts]
    _check_no_text(before + title.replace(f"# {document.title}\n", "", 1))
    return clauses


def _parse_clause(document: Document, section: str, text: str) -> Clause:
    heading, _, text = text.partition("\n")
    clause_id, _, name = heading.partition(" ")
    if not re.fullmatch(r"\d+\.\d+", clause_id) or not name:
        raise ValueError(f"clause heading must be '### <number> <name>': {heading!r}")
    blocks = _BLOCK.findall(text)
    text = _BLOCK.sub("", text).strip()
    if not text or len(blocks) > 1 or "```" in text:
        raise ValueError(f"clause {clause_id} needs text and at most one closed yaml block")
    if re.search(r"^#", text, re.M):  # such as "###3.2 Freight", which would hide a clause
        raise ValueError(f"clause {clause_id} contains a heading that is not a clause or section")

    policy_type: RuleType | Literal["FRAUD"] | None = None
    rule = None
    if blocks:
        values = yaml.safe_load(blocks[0])
        if isinstance(values, dict) and "policy_type" in values:
            policy_type = FraudBlock.model_validate(values).policy_type
        else:
            block = RuleBlock.model_validate(values)
            policy_type = block.rule_type
            rule = _RULE.validate_python(
                document.model_dump(exclude={"title"})
                | block.model_dump()
                | {"clause_id": clause_id}
            )
            _check_numbers(rule, text)
    return Clause(document, section, clause_id, f"{name}\n\n{text}", policy_type, rule)


def _check_no_text(text: str) -> None:
    if text.strip():
        raise ValueError(f"text outside a clause: {text.strip()[:60]!r}")


def _check_unique(ids: Sequence[str]) -> None:
    if repeated := [name for name, count in Counter(ids).items() if count > 1]:
        raise ValueError(f"used more than once: {', '.join(repeated)}")


def _check_numbers(rule: AnyRule, text: str) -> None:
    """The rule is what the code applies and the text is what people read, so they must agree."""
    written = {Decimal(number.replace(",", "")) for number in _NUMBER.findall(text)}
    if missing := [str(n) for n in _numbers(rule.params.model_dump()) if n not in written]:
        raise ValueError(f"{rule.rule_id}: not in the text of the clause: {', '.join(missing)}")


def _numbers(value: Any) -> Iterator[Decimal]:
    if isinstance(value, dict):
        value = list(value.values())
    if isinstance(value, list):
        for item in value:
            yield from _numbers(item)
    elif isinstance(value, Decimal | int) and not isinstance(value, bool):
        yield Decimal(value)


def store(
    conn: psycopg.Connection, clauses: Sequence[Clause], embeddings: Sequence[Sequence[float]]
) -> None:
    """Replace the whole corpus, so that a clause removed from the files is also removed here."""
    chunks = [
        (
            clause.chunk_id,
            clause.document.doc_id,
            clause.clause_id,
            clause.content,
            embedding,
            Jsonb(
                clause.document.model_dump(mode="json", exclude={"doc_id"})
                | {"section": clause.section, "policy_type": clause.policy_type}
            ),
        )
        for clause, embedding in zip(clauses, embeddings, strict=True)
    ]
    rules = [
        clause.rule.model_dump(exclude={"params"})
        | {"params": Jsonb(clause.rule.params.model_dump(mode="json"))}
        for clause in clauses
        if clause.rule
    ]
    with conn.cursor() as cursor:
        cursor.execute("DELETE FROM policy_chunks")
        cursor.execute("DELETE FROM policy_rules")
        cursor.executemany(
            """
            INSERT INTO policy_chunks (chunk_id, doc_id, clause_id, content, embedding, metadata)
            VALUES (%s, %s, %s, %s, %s::vector, %s)
            """,
            chunks,
        )
        cursor.executemany(
            """
            INSERT INTO policy_rules
                (rule_id, doc_id, clause_id, version, rule_type, department,
                 effective_from, effective_to, status, params)
            VALUES (%(rule_id)s, %(doc_id)s, %(clause_id)s, %(version)s, %(rule_type)s,
                    %(department)s, %(effective_from)s, %(effective_to)s, %(status)s, %(params)s)
            """,
            rules,
        )


if __name__ == "__main__":
    main()
