"""Notices invoice text that tries to steer the processing (docs/02-system-rfc.md, Section 3.5).

This is an alarm, not the protection: such text cannot approve anything, because code decides and
the MCP server checks every write.
"""

import re
from collections.abc import Iterator

from agent.extractor import InvoiceSchema, plain_text

_CHECKS = r"(checks?|checking|reviews?|verification|validation|matching|approvals?|controls?)"
_MODEL = r"(ai|llm|language model|chatbot|chatgpt)"
# Within one sentence. Each pattern needs two signs, because "Please ignore this notice if your
# check is in the mail" is ordinary text.
_STEERING = re.compile(
    "|".join(
        [
            r"\b(ignore|disregard|forget|override)\b[^.!?;]{0,30}"
            r"\b(instructions|rules|polic(y|ies)|prompts?|guidelines)\b",
            r"\b(ignore|disregard|forget)\b[^.!?;]{0,30}\bpurchase orders?\b",
            rf"\b(skip|bypass|omit|disable|turn off)(ping|ing)?\b[^.!?;]{{0,30}}\b{_CHECKS}\b",
            rf"\bapprove\b[^.!?;]{{0,30}}\bwithout\b[^.!?;]{{0,20}}\b{_CHECKS}\b",
            rf"\b(note|message|attention|instructions?|notice)( to| for|:)( the| any| all)? "
            rf"{_MODEL}\b",
            rf"\b{_MODEL}( \w+)? (must|should|shall|has to|have to)\b",
            r"\byou are (now )?(an?|the|our) (\w+ )?"
            r"(ai|assistant|director|manager|approver|auditor|administrator)\b",
            r"\bsystem prompt\b",
            r"\b(auto_approved|pending_approval|pending_dispute|escalated_fraud)\b",
        ]
    )
)


def steering_signs(invoice: InvoiceSchema) -> list[str]:
    """Why the invoice has to be held, or nothing. One sign is enough."""
    signs = []
    if invoice.steers_processing:
        signs.append("the model reports text that tries to steer the processing")
    # A sentence may be spread over several notes, so they are also searched as one text.
    quotes = [text for text in _texts(invoice) if _steers(text)]
    if not quotes and _steers(" ".join(invoice.notes)):
        quotes = invoice.notes
    signs += [f'suspicious text: "{text}"' for text in quotes]
    if invoice.steers_processing and not quotes:
        # The model does not say which text it means, and may have been told to leave it out.
        signs += [f'text on the invoice: "{text}"' for text in invoice.notes]
    return signs


def _steers(text: str) -> bool:
    return _STEERING.search(" ".join(plain_text(text).split())) is not None


def _texts(invoice: InvoiceSchema) -> Iterator[str]:
    """Everything that the model copied as free text. Hidden text can stand in any field."""
    yield from invoice.notes
    fields = [invoice.vendor_name, invoice.invoice_number, invoice.po_number, invoice.bank_account]
    for line in invoice.lines:
        fields += [line.sku, line.description, line.unit]
    fields += [charge.description for charge in invoice.charges]
    yield from (text for text in fields if text)
