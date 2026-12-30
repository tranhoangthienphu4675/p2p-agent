"""Questions in other words than the documents, because a rewrite can ask in any words.

20 questions, each with the clause that answers it. Two departments have clauses of their own.
"""

from mcp_odoo_server.schemas import Department

FREE_QUESTIONS: dict[str, list[str]] = {
    "TOLERANCE": [
        "How far may the invoiced unit price deviate from the ordered price before a human must "
        "sign off?",
        "allowed price variance percentage and amount for automatic approval",
        "vendor charged slightly more per item than agreed, is that acceptable",
        "maximum overcharge accepted without review",
    ],
    "SURCHARGE": [
        "Is an unlisted shipping fee on an invoice allowed?",
        "freight surcharge limit urgent order",
        "delivery cost added that was not ordered",
        "transport fee maximum for rush orders",
    ],
    "APPROVAL_MATRIX": [
        "Who has to sign an invoice of a given amount?",
        "approval limits by role and invoice total",
        "manager or director authority threshold",
        "which role decides on a bill of 1500 dollars",
    ],
    "SPLIT": [
        "Several small bills from one supplier in the same week to avoid the limit",
        "splitting purchases below approval threshold",
        "combined total of invoices close in date",
        "structuring orders to stay under the sign-off level",
    ],
    "FRAUD": [
        "supplier announces a new IBAN for remittance",
        "invoice bank account differs from vendor master",
        "business email compromise changed payment details",
        "footer asks to pay into another account",
    ],
}
GENERAL_CLAUSES = {
    "TOLERANCE": ("GEN-2026", "3.1"),
    "SURCHARGE": ("GEN-2026", "3.2"),
    "APPROVAL_MATRIX": ("GEN-2026", "4.1"),
    "SPLIT": ("GEN-2026", "4.2"),
    "FRAUD": ("GEN-2026", "5.1"),
}
ADDENDUM_CLAUSES = {
    ("IT", "TOLERANCE"): ("IT-2026", "2.1"),
    ("PROD", "SURCHARGE"): ("PROD-2026", "2.1"),
}


def expected_clause(topic: str, department: Department) -> tuple[str, str]:
    return ADDENDUM_CLAUSES.get((department, topic), GENERAL_CLAUSES[topic])
