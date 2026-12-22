# Interface Contracts, Odoo Mapping & MCP Tool Specification

- **Version:** 1.0 (Frozen)
- **Protocol:** MCP Python SDK (stdio or streamable HTTP) between Agent and `mcp_odoo_server`
- **Rule:** Monetary fields in Pydantic/JSON transport strictly as decimal strings (e.g., `"1050.00"`), parsed internally as `Decimal`. Never use IEEE-754 `float`.

## 1. Odoo Community 18.0 Model Mapping
| Domain Concept | Odoo Model | Key Fields Read/Written |
| :--- | :--- | :--- |
| Vendor Master | `res.partner` | `id`, `name`, `vat`, `bank_ids` (`acc_number`), `supplier_rank`, `active` |
| Purchase Order | `purchase.order` + `purchase.order.line` | `id`, `name`, `partner_id`, `state`, `currency_id`, `order_line`, `note` (carries dept & urgency metadata tag) |
| Goods Receipt (GRN) | `stock.picking` + `stock.move` | `id`, `name`, `origin` (PO ref), `picking_type_code='incoming'`, `state='done'`, `move_ids` (`product_id`, `quantity`) |
| Vendor Bill | `account.move` (`move_type='in_invoice'`) | `id`, `name`, `ref` (vendor invoice number), `partner_id`, `invoice_origin`, `state` (`draft` only), `amount_total`, `invoice_line_ids` |
| Hold / Dispute Note | `mail.message` (chatter) + `mail.activity` | Posted onto linked `purchase.order` (and draft bill if present) with structured risk code and audit link |

## 2. MCP Tool Catalog (6 Tools Only)
### Read-Only Tools (Autonomous)
| Tool Name | Input Parameters | Output Summary |
| :--- | :--- | :--- |
| `get_vendor_profile` | `vendor_identifier: str` (name or VAT) | `{vendor_id, name, vat, active, verified_bank_accounts: list[str]}` |
| `get_purchase_order` | `po_number: str` | `{po_id, po_number, vendor_id, state, department, is_urgent: bool, currency, lines: [{line_id, sku, name, uom, qty_ordered, unit_price}]}` |
| `list_goods_receipts` | `po_number: str` | `{po_number, receipts: [{grn_name, state, date_done, items: [{sku, uom, qty_received}]}]}` |
| `list_existing_bills` | `po_number: str, vendor_id: int` | `{bills: [{bill_id, invoice_ref, state, amount_total, invoice_date}]}` |

### Write Tools (Strictly Gated)
| Tool Name | Input Parameters | Authorization & Side-Effect |
| :--- | :--- | :--- |
| `create_draft_vendor_bill` | `idempotency_key: str, po_number: str, vendor_id: int, invoice_ref: str, invoice_date: str, lines: list[BillLine], decision_summary: str, citations: list[str]` | Creates `account.move` strictly in `state='draft'`. Never posts/pays. Requires matching deterministic approval flag OR verified HITL `approval_id`. |
| `place_payment_hold` | `idempotency_key: str, po_number: str, invoice_ref: str, risk_code: Literal["QTY_OVERBILLING", "PRICE_DISPUTE", "BANK_CHANGE_RISK", "PROMPT_INJECTION", "SPLIT_INVOICE"], reason: str, evidence_summary: str` | Writes structured hold note + follow-up activity in Odoo chatter on `purchase.order` and persists hold record in `agent_db`. Never modifies vendor master bank records. |

## 3. Idempotency & Error Contract
- **Idempotency Key Formula:** `sha256(f"{vendor_id}:{normalized_invoice_ref}:{action_type}")`.
- **Replay Behavior:** Stored in `agent_db.idempotency_records`. Re-calling a Write tool with an existing key returns the original `erp_record_id` with `replayed=true` without creating a duplicate Odoo record.
- **Standard Error Codes:** `VENDOR_NOT_FOUND`, `PO_NOT_FOUND`, `INVALID_AMOUNT_FORMAT`, `IDEMPOTENCY_CONFLICT`, `POLICY_GATE_DENIED`, `ODOO_RPC_TIMEOUT`, `ODOO_RPC_ERROR`.

## 4. `agent_db` Core Tables (Minimal Schema)
1. `policy_chunks` (`chunk_id`, `doc_id`, `clause_id`, `content`, `embedding vector`, `tsv tsvector`, metadata JSONB)
2. `idempotency_records` (`idempotency_key PK`, `action_type`, `erp_record_id`, `payload_hash`, `created_at`)
3. `approval_requests` (`thread_id PK`, `invoice_ref`, `po_number`, `required_role`, `status`, `brief_json`, `decision`, `decided_by`, `decided_at`)
4. `audit_logs` (`event_id`, `thread_id`, `step_name`, `actor`, `input_digest`, `output_json`, `tokens_in`, `tokens_out`, `latency_ms`, `created_at` — append-only)
5. LangGraph checkpoint tables (managed by `langgraph-checkpoint-postgres`).