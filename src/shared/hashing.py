"""Idempotency keys and payload hashes (docs/03-contracts-mcp.md, Section 3).

The graph computes them before a write and the MCP server computes them again.
"""

import hashlib
import json
import unicodedata
from collections.abc import Sequence
from datetime import date
from typing import Any, Literal

from shared.types import BillLine

ActionType = Literal["create_draft_vendor_bill", "place_payment_hold"]


def normalize_invoice_ref(invoice_ref: str) -> str:
    text = unicodedata.normalize("NFKC", invoice_ref).upper()
    normalized = "".join(char for char in text if char.isalnum())
    if not normalized:
        raise ValueError("invoice_ref has no letters or digits")
    return normalized


def idempotency_key(vendor_key: int | str, invoice_ref: str, action_type: ActionType) -> str:
    return _sha256(f"{vendor_key}:{normalize_invoice_ref(invoice_ref)}:{action_type}")


def bill_payload_hash(
    *,
    vendor_id: int,
    po_number: str,
    invoice_ref: str,
    invoice_date: date,
    lines: Sequence[BillLine],
) -> str:
    return _hash_json(
        {
            "vendor_id": vendor_id,
            "po_number": po_number,
            "invoice_ref": invoice_ref,
            "invoice_date": invoice_date.isoformat(),
            "lines": [line.model_dump(mode="json") for line in lines],
        }
    )


def hold_payload_hash(*, po_number: str | None, invoice_ref: str, risk_code: str) -> str:
    return _hash_json({"po_number": po_number, "invoice_ref": invoice_ref, "risk_code": risk_code})


def _hash_json(payload: dict[str, Any]) -> str:
    return _sha256(json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False))


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()
