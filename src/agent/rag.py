"""Policy search (docs/02-system-rfc.md, Section 2).

The rules say which clauses apply; the search has to find them. A clause that is not found counts
as missing evidence, and the invoice goes to a human.
"""

from collections import defaultdict
from collections.abc import Callable, Iterable, Sequence
from datetime import date
from functools import cache
from pathlib import Path
from typing import LiteralString

import psycopg
from fastembed import TextEmbedding
from fastembed.rerank.cross_encoder import TextCrossEncoder
from psycopg.rows import class_row, dict_row
from pydantic import Field, TypeAdapter

from agent.matching import ClauseRef
from agent.models import AnyRule, PolicyRule, RuleType, SurchargeRule, Text
from agent.providers import ModelError, ModelProvider
from mcp_odoo_server.schemas import Department
from shared.types import ContractModel

EMBEDDING_MODEL = "BAAI/bge-small-en-v1.5"
RERANK_MODEL = "Xenova/ms-marco-MiniLM-L-6-v2"
MAX_TOKENS = 512  # the model silently ignores the rest of a longer text
# The default is a temporary folder, so the models would be downloaded again after a restart.
MODEL_CACHE = Path.home() / ".cache/fastembed"

CANDIDATES = 20
CONTEXT_SIZE = 5
RRF_K = 60

_RULES: TypeAdapter[list[AnyRule]] = TypeAdapter(list[PolicyRule])

_DEPARTMENTS: dict[Department, str] = {"FIN": "Finance", "IT": "IT", "PROD": "Production"}
_QUESTIONS: dict[RuleType, str] = {
    "TOLERANCE": "How much may invoice prices differ from the purchase order of the {department} "
    "department to be approved automatically?",
    "SURCHARGE": "When may a {fee} charge that is not on the purchase order of the {department} "
    "department be approved automatically?",
    "APPROVAL_MATRIX": "Who must approve an invoice of the {department} department, depending on "
    "the invoice total?",
    "SPLIT": "What applies when several invoices of one vendor are dated close together and reach "
    "a higher approval limit?",
}

# Both searches filter first, so an expired clause or one of another department is never ranked.
_IN_FORCE: LiteralString = """
    metadata->>'status' = 'ACTIVE'
    AND metadata->>'department' IN ('ALL', %(department)s)
    AND %(invoice_date)s BETWEEN (metadata->>'effective_from')::date
                             AND (metadata->>'effective_to')::date
"""
_BY_MEANING: LiteralString = f"""
    SELECT doc_id, clause_id, content FROM policy_chunks
    WHERE {_IN_FORCE}
    ORDER BY embedding <=> %(embedding)s::vector, chunk_id
    LIMIT %(limit)s
"""
# plainto_tsquery asks for all words of the question, but one is enough here.
_BY_WORDS: LiteralString = f"""
    SELECT doc_id, clause_id, content
    FROM policy_chunks, (
        SELECT replace(plainto_tsquery('english', %(question)s)::text, '&', '|')::tsquery AS words
    ) AS query
    WHERE {_IN_FORCE} AND tsv @@ words
    ORDER BY ts_rank(tsv, words, 1) DESC, chunk_id
    LIMIT %(limit)s
"""

# Turns questions that found nothing into better ones, in the same order.
Rewrite = Callable[[Sequence[str]], Sequence[str]]

_REWRITE_INSTRUCTIONS = """\
Each question was sent to a search over the purchasing policy of a company, but the right clause
was not found. Ask every question again in other words that such a policy would use. Keep its
meaning and the department. Do not answer it, and do not add amounts or limits.

Return as many questions as you received, in the same order.
"""


class PolicyClause(ContractModel):
    doc_id: str
    clause_id: str
    content: str

    @property
    def ref(self) -> ClauseRef:
        return self.doc_id, self.clause_id


class PolicySearch(ContractModel):
    rule_id: str
    question: str
    clauses: list[PolicyClause]  # Context@5, the best one first


class PolicyEvidence(ContractModel):
    clauses: list[PolicyClause]  # the governing clauses that were found
    searches: list[PolicySearch]  # every search, for the audit log

    @property
    def context(self) -> set[ClauseRef]:
        """The input for evaluate_policy."""
        return {clause.ref for clause in self.clauses}


class Citation(ContractModel):
    doc_id: Text
    clause_id: Text
    excerpt: Text


def load_rules(conn: psycopg.Connection) -> list[AnyRule]:
    """All rules, also expired ones: governing_rule picks the one in force."""
    with conn.cursor(row_factory=dict_row) as cursor:
        rows = cursor.execute("SELECT * FROM policy_rules ORDER BY rule_id").fetchall()
    return _RULES.validate_python(rows)


def find_evidence(
    conn: psycopg.Connection,
    required: Iterable[tuple[RuleType, AnyRule | None]],
    department: Department | None,
    invoice_date: date,
    rewrite: Rewrite,
) -> PolicyEvidence:
    """Search the clause of every rule from required_rules, with a second try for missing ones."""
    evidence = PolicyEvidence(clauses=[], searches=[])
    if department is None:
        return evidence

    def search(questions: Sequence[tuple[AnyRule, str]]) -> list[tuple[AnyRule, str]]:
        """Add what is found to the evidence and return the questions without a result."""
        missing = []
        for rule, question in questions:
            clauses = search_clauses(conn, question, department, invoice_date)
            evidence.searches.append(
                PolicySearch(rule_id=rule.rule_id, question=question, clauses=clauses)
            )
            governing = [
                clause for clause in clauses if clause.ref == (rule.doc_id, rule.clause_id)
            ]
            evidence.clauses.extend(governing)
            if not governing:
                missing.append((rule, question))
        return missing

    missing = search([(rule, question_for(rule, department)) for _, rule in required if rule])
    if missing:
        questions = rewrite([question for _, question in missing])
        rules = [rule for rule, _ in missing]
        search(list(zip(rules, questions, strict=True)))
    return evidence


class _Questions(ContractModel):
    questions: list[Text] = Field(min_length=1)


def rewrite_with(provider: ModelProvider) -> Rewrite:
    """One model call per invoice. The questions come from code and hold no text of the invoice."""

    def rewrite(questions: Sequence[str]) -> Sequence[str]:
        try:
            answer = provider.ask(
                "rewrite_query",
                _REWRITE_INSTRUCTIONS,
                _Questions,
                data={"questions": list(questions)},
            )
        except ModelError:
            return questions  # they find nothing again, so a human decides
        return answer.questions if len(answer.questions) == len(questions) else questions

    return rewrite


def search_clauses(
    conn: psycopg.Connection, question: str, department: Department, invoice_date: date
) -> list[PolicyClause]:
    """Context@5: the best clauses in force for the department on the invoice date."""
    candidates = fuse(rank_clauses(conn, question, department, invoice_date))[:CANDIDATES]
    if not candidates:
        return []
    scores = list(_rerank_model().rerank(question, [clause.content for clause in candidates]))
    best = sorted(range(len(candidates)), key=lambda position: -scores[position])
    return [candidates[position] for position in best[:CONTEXT_SIZE]]


def rank_clauses(
    conn: psycopg.Connection, question: str, department: Department, invoice_date: date
) -> list[list[PolicyClause]]:
    """The clauses in force, once by meaning and once by words."""
    (embedding,) = _embedding_model().query_embed(question)
    params = {
        "question": question,
        "embedding": embedding.tolist(),
        "department": department,
        "invoice_date": invoice_date,
        "limit": CANDIDATES,
    }
    with conn.cursor(row_factory=class_row(PolicyClause)) as cursor:
        return [
            cursor.execute(statement, params).fetchall() for statement in (_BY_MEANING, _BY_WORDS)
        ]


def fuse(rankings: Sequence[Sequence[PolicyClause]]) -> list[PolicyClause]:
    """Reciprocal Rank Fusion: a clause that is high in several rankings comes first."""
    clauses = {clause.ref: clause for ranking in rankings for clause in ranking}
    scores: defaultdict[ClauseRef, float] = defaultdict(float)
    for ranking in rankings:
        for position, clause in enumerate(ranking, start=1):
            scores[clause.ref] += 1 / (RRF_K + position)
    return [clauses[ref] for ref in sorted(scores, key=lambda ref: (-scores[ref], ref))]


def cite(clause: PolicyClause) -> Citation:
    """Quote the whole clause, so that no condition is left out."""
    return Citation(doc_id=clause.doc_id, clause_id=clause.clause_id, excerpt=clause.content)


def is_grounded(citation: Citation, clauses: Iterable[PolicyClause]) -> bool:
    """Whether the citation quotes one of these clauses word for word, apart from line breaks."""
    excerpt = " ".join(citation.excerpt.split())
    return any(
        clause.ref == (citation.doc_id, citation.clause_id)
        and excerpt in " ".join(clause.content.split())
        for clause in clauses
    )


def embed_clauses(texts: Sequence[str]) -> list[list[float]]:
    """For the ingestion, with the same model as the questions."""
    model = _embedding_model()
    for text in texts:
        if model.token_count(text) >= MAX_TOKENS:
            raise ValueError(f"clause is too long for the embedding model: {text[:60]!r}")
    return [vector.tolist() for vector in model.passage_embed(texts)]


def question_for(rule: AnyRule, department: Department) -> str:
    fee = rule.params.surcharge_type.lower() if isinstance(rule, SurchargeRule) else ""
    return _QUESTIONS[rule.rule_type].format(department=_DEPARTMENTS[department], fee=fee)


@cache
def _embedding_model() -> TextEmbedding:
    return TextEmbedding(EMBEDDING_MODEL, cache_dir=str(MODEL_CACHE))


@cache
def _rerank_model() -> TextCrossEncoder:
    return TextCrossEncoder(RERANK_MODEL, cache_dir=str(MODEL_CACHE))
