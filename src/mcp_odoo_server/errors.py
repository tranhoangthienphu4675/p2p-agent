"""Standard tool errors (docs/03-contracts-mcp.md, Section 3)."""

from typing import Literal

from mcp.server.mcpserver.exceptions import ToolError

ErrorCode = Literal[
    "VENDOR_NOT_FOUND",
    "PO_NOT_FOUND",
    "INVALID_AMOUNT_FORMAT",
    "IDEMPOTENCY_CONFLICT",
    "POLICY_GATE_DENIED",
    "ODOO_RPC_TIMEOUT",
    "ODOO_RPC_ERROR",
]


class ToolFailure(ToolError):
    """An expected failure; the client sees `<code>: <message>`."""

    def __init__(self, code: ErrorCode, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
