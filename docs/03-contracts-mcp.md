# Interface Contracts, Odoo Mapping & MCP Tool Specification

- **Version:** 1.15 (Frozen)
- **Changes in 1.15:** which name is the `vendor_name`, and that an assigned invoice counts as new payment details (Section 5). No table, tool signature or field changed.
- **Changes in 1.14:** `steers_processing` in the extracted invoice (Section 5); `hold_reason` in the result of a run (Section 6). No table or tool signature changed.
- **Changes in 1.13:** HTTP API (Section 6); content of `brief_json` and `info_notes` (Section 4). No table or tool signature changed.
- **Changes in 1.12:** `audit_logs` also holds the answer to an approval request (Section 4); line mappings confirmed by a human (Section 5.1). No table or tool signature changed.
- **Changes in 1.11:** what `audit_logs` and `decision_records` contain, and the role `AP` in `approval_requests` (Section 4). No table or tool signature changed.
- **Changes in 1.10:** `create_draft_vendor_bill` refuses to bill more than was received (Section 2.1).
- **Changes in 1.9:** format of an extracted invoice (Section 5) and of its line mapping (Section 5.1).
- **Changes in 1.8:** format of the policy documents (Section 4.1); `policy_chunks` holds one row per clause with a 384-dimension vector and no vector index.
- **Changes in 1.7:** `qty_invoiced` on purchase order lines (Section 2.1); approval tiers must start at zero and have no gaps (Section 4).
- **Changes in 1.6:** `BillLine`, write tool outputs, hash and normalization details, error text format, retry rule, extra checks before a bill is created (Sections 2.1 and 3).
- **Changes in 1.5:** format of the department and urgency tag on purchase orders (Section 1.1); the Odoo field is `notes`, not `note`.
- **Changes in 1.4:** `place_payment_hold` works without a PO or a resolved vendor (`po_number` optional, `vendor_key` in the idempotency key); hold details stored in the new `payment_holds` table.
- **Changes in 1.3:** `SPLIT` rule type; `approval_requests` status values and `info_notes`.
- **Changes in 1.2:** `policy_rules` table and rule parameter schemas; `rule_ids` on `decision_records`.
- **Changes in 1.1:** write authorization via `thread_id`/`approval_id`, vendor-wide duplicate lookup, `LINE_MISMATCH`, `decision_records` table.
- **Protocol:** MCP Python SDK (stdio or streamable HTTP) between Agent and `mcp_odoo_server`
- **Rule:** Monetary fields in Pydantic/JSON transport strictly as decimal strings (e.g., `"1050.00"`), parsed internally as `Decimal`. Never use IEEE-754 `float`.

## 1. Odoo Community 18.0 Model Mapping
| Domain Concept | Odoo Model | Key Fields Read/Written |
| :--- | :--- | :--- |
| Vendor Master | `res.partner` | `id`, `name`, `vat`, `bank_ids` (`acc_number`), `supplier_rank`, `active` |
| Purchase Order | `purchase.order` + `purchase.order.line` | `id`, `name`, `partner_id`, `state`, `currency_id`, `order_line`, `notes` (carries dept & urgency metadata tag, Section 1.1) |
| Goods Receipt (GRN) | `stock.picking` + `stock.move` | `id`, `name`, `origin` (PO ref), `picking_type_code='incoming'`, `state='done'`, `move_ids` (`product_id`, `quantity`) |
| Vendor Bill | `account.move` (`move_type='in_invoice'`) | `id`, `name`, `ref` (vendor invoice number), `partner_id`, `invoice_origin`, `state` (`draft` only), `amount_total`, `invoice_line_ids` |
| Hold / Dispute Note | `mail.message` (chatter) + `mail.activity` | Posted onto linked `purchase.order` (and draft bill if present) with structured risk code and audit link |

### 1.1 Purchase Order Tag
`purchase.order.notes` contains the text `department=<PROD|IT|FIN>; is_urgent=<true|false>`, for example `department=FIN; is_urgent=false`. Odoo stores the field as HTML, so readers must search for the tag inside the markup. If the tag is missing or malformed, `get_purchase_order` returns `department: null` and `is_urgent: false`; the case then has insufficient policy evidence and goes to a human.

## 2. MCP Tool Catalog (6 Tools Only)
### Read-Only Tools (Autonomous)
| Tool Name | Input Parameters | Output Summary |
| :--- | :--- | :--- |
| `get_vendor_profile` | `vendor_identifier: str` (name or VAT) | `{vendor_id, name, vat, active, verified_bank_accounts: list[str]}` |
| `get_purchase_order` | `po_number: str` | `{po_id, po_number, vendor_id, state, department, is_urgent: bool, currency, lines: [{line_id, sku, name, uom, qty_ordered, qty_invoiced, unit_price}]}` |
| `list_goods_receipts` | `po_number: str` | `{po_number, receipts: [{grn_name, state, date_done, items: [{sku, uom, qty_received}]}]}` |
| `list_existing_bills` | `vendor_id: int, po_number: str \| None = None` (omit `po_number` for duplicate checks: all bills of the vendor) | `{bills: [{bill_id, invoice_ref, po_number, state, amount_total, invoice_date}]}` |

### Write Tools (Strictly Gated)
| Tool Name | Input Parameters | Authorization & Side-Effect |
| :--- | :--- | :--- |
| `create_draft_vendor_bill` | `idempotency_key: str, thread_id: str, approval_id: str \| None, po_number: str, vendor_id: int, invoice_ref: str, invoice_date: str, lines: list[BillLine], decision_summary: str, citations: list[str]` | Creates `account.move` strictly in `state='draft'`. Never posts/pays. Requires a verified authorization (see below). |
| `place_payment_hold` | `idempotency_key: str, invoice_ref: str, risk_code: Literal["QTY_OVERBILLING", "PRICE_DISPUTE", "BANK_CHANGE_RISK", "PROMPT_INJECTION", "SPLIT_INVOICE", "LINE_MISMATCH"], reason: str, evidence_summary: str, po_number: str \| None = None` | Persists hold record in `agent_db.payment_holds` and, when `po_number` is given, writes structured hold note + follow-up activity in Odoo chatter on `purchase.order`. Omit `po_number` when the invoice has none or it does not exist in Odoo. Never modifies vendor master bank records. |

**Write authorization (enforced inside the MCP server, not only in the graph).** `create_draft_vendor_bill` recomputes `payload_hash` from its input and reads `agent_db`. It proceeds only if one of these exists for `thread_id` with the same `payload_hash`:
- a `decision_records` row with `verdict = 'AUTO_APPROVED'`; or
- the `approval_requests` row for `approval_id`, with `decision = 'APPROVE'` and `hitl_reason` in (`VARIANCE_APPROVAL`, `INSUFFICIENT_POLICY_EVIDENCE`).

Otherwise it returns `POLICY_GATE_DENIED`. `payload_hash` is the SHA-256 of canonical JSON over `vendor_id`, `po_number`, `invoice_ref`, `invoice_date`, and `lines`.

### 2.1 Tool Details
- **`get_vendor_profile`** compares the whole name or VAT, ignoring case. Archived vendors are returned with `active: false`. Several matches count as `VENDOR_NOT_FOUND`, so that a human picks the right one.
- **`get_purchase_order`**: `qty_invoiced` is what other bills already claim of the order line, in its unit of measure. Odoo counts draft and posted bills, leaves out cancelled ones and subtracts credit notes. A bill entered by hand counts only if its lines are linked to the order.
- **`list_goods_receipts`** returns only incoming receipts in state `done`.
- **`list_existing_bills`** returns bills in every state, including `cancel`; the caller filters.
- **`BillLine`**: `{line_id: int | null, description: str, qty: str, unit_price: str}`. `line_id` is the order line from `get_purchase_order`, and `qty` and `unit_price` use its unit of measure. It is null only for an approved surcharge. `qty` is above zero, `unit_price` is not negative, and both have at most two decimals, because Odoo would silently round more.
- **`create_draft_vendor_bill`** returns `{bill_id, state, amount_total, replayed}`. After the authorization check it also refuses, with `POLICY_GATE_DENIED`, an order that is not confirmed, a vendor other than the order's vendor, a line of another order, and a quantity that together with earlier bills is above what was received. No approval overrides the quantity check. Calls for the same order run one after the other, so two invoices for the same goods cannot both pass. Bills carry no tax in v1.0. The decision summary, citations and idempotency key are stored in `narration`.
- **`place_payment_hold`** returns `{erp_record_id, replayed}`, where `erp_record_id` is the chatter message.

## 3. Idempotency & Error Contract
- **Idempotency Key Formula:** `sha256(f"{vendor_key}:{normalized_invoice_ref}:{action_type}")`. `vendor_key` is the `vendor_id`. Only for `place_payment_hold`, it falls back to `thread_id` when the vendor is not resolved (e.g., `HOLD_SECURITY` before the ERP lookup).
  - `normalized_invoice_ref` is the Unicode NFKC form in upper case with everything except letters and digits removed: `inv/44-70 651` becomes `INV4470651`.
  - `action_type` is the tool name. `create_draft_vendor_bill` recomputes the key and rejects any other value.
- **`payload_hash` input:** compact JSON with sorted keys; amounts as canonical decimal strings, `invoice_date` as `YYYY-MM-DD`, lines in the given order. For a hold it covers `po_number`, `invoice_ref` and `risk_code`, because the reason text may differ between retries.
- **`IDEMPOTENCY_CONFLICT`** is returned when the key was used with another payload, when the key does not follow the formula, or when Odoo already has a bill of this vendor with the same normalized reference, for example one entered by hand.
- **Lost responses:** the key and payload hash are also written into the Odoo record. If Odoo saved a record but the answer was lost, the next call finds it and returns `replayed=true` instead of creating a second one.
- **Retries:** read calls are retried up to 2 times with exponential backoff on connection errors and timeouts. Write calls are never retried inside the server.
- **Replay Behavior:** Stored in `agent_db.idempotency_records`. Re-calling a Write tool with an existing key returns the original `erp_record_id` (null for a hold without a PO) with `replayed=true` without creating a duplicate Odoo record.
- **Standard Error Codes:** `VENDOR_NOT_FOUND`, `PO_NOT_FOUND`, `INVALID_AMOUNT_FORMAT`, `IDEMPOTENCY_CONFLICT`, `POLICY_GATE_DENIED`, `ODOO_RPC_TIMEOUT`, `ODOO_RPC_ERROR`. A failed call has `is_error = true`, and its text contains the code followed by a colon and a message.

## 4. `agent_db` Core Tables (Minimal Schema)
1. `policy_chunks` (`chunk_id PK`, `doc_id`, `clause_id`, `content`, `embedding vector(384)`, `tsv tsvector`, metadata JSONB) — one row per clause, `chunk_id` is `<doc_id>:<clause_id>`; written only by policy ingestion, read-only at runtime. There is no vector index: the hard filter leaves few rows, and an approximate index is searched before the filter, so it could miss a clause.
2. `idempotency_records` (`idempotency_key PK`, `action_type`, `erp_record_id`, `payload_hash`, `created_at`)
3. `approval_requests` (`approval_id PK`, `thread_id` indexed, `hitl_reason`, `payload_hash` (null for reasons that do not authorize a write), `invoice_ref`, `po_number` (nullable), `required_role`, `status` (`PENDING` | `INFO_REQUESTED` | `DECIDED`), `info_notes JSONB`, `brief_json`, `decision`, `decided_by`, `decided_at`). One thread may have several rows over time, but at most one not yet `DECIDED`. `required_role` is `AP` for reasons that do not authorize a write. `brief_json` holds the Approval Brief (`question`, `summary`, `points`, `citations`) and the data behind it. `info_notes` is a list of `{kind: "QUESTION" | "ANSWER", author, text, at}`.
4. `audit_logs` (`event_id`, `thread_id`, `step_name`, `actor`, `input_digest`, `output_json`, `tokens_in`, `tokens_out`, `latency_ms`, `created_at` — append-only). One row per step, written when the step ends, and one final row per run. `output_json` holds the result of the step and its model calls with their cost. The answer to an approval request is a row with `step_name = 'HITL_DECISION'` and the approver as `actor`, written in the same transaction as `approval_requests.decision`. It holds the role, reason, PO number and corrected lines, and the graph reads it from there. Questions and their answers are rows too (`HITL_QUESTION`, `HITL_INFO`), but the graph never reads them.
5. `decision_records` (`decision_id PK`, `thread_id`, `verdict`, `rule_ids`, `payload_hash`, `created_at`) — written by the graph only after both check gates complete, for `AUTO_APPROVED`. The other decisions authorize nothing and are in `audit_logs`.
6. `policy_rules` (`rule_id PK`, `doc_id`, `clause_id`, `version`, `rule_type`, `department`, `effective_from`, `effective_to`, `status`, `params JSONB`) — written only by policy ingestion, read-only at runtime.
7. `payment_holds` (`idempotency_key PK` referencing `idempotency_records`, `po_number` (nullable), `invoice_ref`, `risk_code`, `reason`, `evidence_summary`, `created_at`) — written only by `place_payment_hold`, in the same transaction as its idempotency record.
8. LangGraph checkpoint tables (managed by `langgraph-checkpoint-postgres`).

### `policy_rules.params` by `rule_type`
Amounts and percentages are decimal strings; `window_days` is a positive integer. Each shape is validated by a Pydantic model; unknown fields are rejected. Approval tiers start at `"0.00"` and each one begins where the previous one ends, so a gap fails the ingestion.
| `rule_type` | `params` |
| :--- | :--- |
| `TOLERANCE` | `{"max_pct": "2.00", "max_abs": "50.00"}` |
| `APPROVAL_MATRIX` | `{"tiers": [{"min_amount": "0.00", "max_amount": "5000.00", "required_role": "MANAGER"}, {"min_amount": "5000.00", "max_amount": null, "required_role": "DIRECTOR"}]}` |
| `SURCHARGE` | `{"surcharge_type": "FREIGHT", "requires_urgent": true, "max_amount": "100.00"}` |
| `SPLIT` | `{"window_days": 7}` |

Values above are examples; real values come from `data/policies/`. `FRAUD` clauses have no rule row because fraud signals always escalate.

### 4.1 Policy Documents
Each file in `data/policies/` is one document. `scripts/ingest_policies.py` replaces the whole content of `policy_chunks` and `policy_rules` in one transaction, or changes nothing if any file is invalid.
- **Front matter** (YAML): `doc_id`, `title`, `version`, `department`, `status`, `effective_from`, `effective_to`. All clauses and rules of the document take these values; a rule block cannot override them.
- **Headings:** `# <title>`, then sections `## <n>. <name>`, then clauses `### <clause_id> <name>`. All text belongs to a clause; text anywhere else fails the ingestion.
- **Rule block:** a clause has at most one fenced `yaml` block, either `rule_id`, `rule_type` and `params`, or only `policy_type: FRAUD`. The block is not part of the stored `content`, so citations quote the text only.
- **Number check:** every number in `params` must appear in the text of its clause.
- **Chunk metadata:** `title`, `section` (the parent heading), `version`, `department`, `status`, `effective_from`, `effective_to` and `policy_type`. `policy_type` is null for a clause without a block, such as the purpose of the policy.
- **Length:** a clause must fit into the embedding model (512 tokens), because the model would silently ignore the rest.

## 5. Extracted Invoice
`InvoiceSchema` in `src/agent/extractor.py` is the only thing that later steps see of an invoice document. All its values are untrusted.
| Field | Content |
| :--- | :--- |
| `vendor_name` | The company name printed as text, not the wording of a logo |
| `invoice_number` | As printed |
| `invoice_date` | `YYYY-MM-DD` |
| `po_number`, `bank_account` | As printed, or null if there is none |
| `currency` | ISO 4217 code; a plain `$` counts as `USD` |
| `lines` | At least one: `sku` and `unit` (null if not printed), `description`, `qty`, `unit_price` |
| `charges` | Amounts added below the lines: `description`, `charge_type` (`FREIGHT`, `TAX`, `OTHER`), `amount` |
| `total_amount` | The printed total |
| `notes` | All other sentences, word for word |
| `announces_bank_change` | Whether the model finds new payment details in the text, or that the invoice was assigned to another company |
| `steers_processing` | Whether the model finds text that tries to steer how the invoice is processed (`docs/02-system-rfc.md`, Section 3.5) |

- **Copy only:** the model never calculates or corrects a value. Totals that do not add up are found by the matching engine.
- **Unreadable:** a required value that cannot be read is empty, which fails the validation. After 2 corrections there is no invoice, and a human takes over.
- **Bank change:** `bank_change_note` is true if the model reports one, or if code finds a cue in `notes` or an account number there other than `bank_account`. Both depend on the text being read; the comparison with Odoo (threat T3) does not.

### 5.1 Line Mapping
`map_lines` returns one `LineMapping` per invoice line: `position` (from 0), `line_id` (null if unknown), `po_units` (order units in one invoice unit), `confidence` (0 to 1), `source` (`EXACT`, `MODEL` or `HUMAN`) and `problem` (the reason for a human). Below `0.85` the line goes to `LINE_MAPPING_CONFIRM`; `line_id` is then only a suggestion.
1. **Code first:** a line with the same item code or description as exactly one order line, in the same unit, is mapped with confidence 1. If several order lines fit, or code and description point to different ones, a human decides.
2. **Model for the rest:** also for every line if a note mentions packages. It receives codes, descriptions, units and package notes, but no prices or quantities. It returns the order line, the pieces per invoice unit and per order unit, and its confidence.
3. **Checks in code:** whatever the confidence is, it becomes 0 if the order line does not exist or contradicts step 1, if each description has a number that the other one lacks (`M10 x 40`, `M8 x 40`), if a package size is not in the text of the invoice or order, or if the factor would have to be rounded.
4. **Human answer:** gives the order line and factor (`line_id`, `po_units`) for every line that is not confirmed, and may correct the others. Code accepts only lines of the order. The corrected lines have the source `HUMAN` and confidence 1.

## 6. HTTP API
`src/api/main.py`, with the same functions on the command line in `src/api/cli.py`.
| Endpoint | Body | Effect |
| :--- | :--- | :--- |
| `POST /invoices` | File: JPEG, PNG or PDF, up to 10 MB | Runs the invoice to its end or first pause |
| `GET /invoices/{thread_id}` | | Status and result of a run |
| `POST /invoices/{thread_id}/continue` | | Goes on after a crash. Changes nothing if the run is finished or waits for a human |
| `GET /approvals` | | Open requests |
| `GET /approvals/{thread_id}` | | Latest request of the run, with its brief and notes |
| `POST /approvals/{thread_id}` | `approval_id`, `decision`, `approver_id`, `approver_role`, and `reason`, `po_number` and `lines` as needed; with `REQUEST_INFO`: `question` | Stores the decision and continues the run, or stores the question |
| `POST /approvals/{thread_id}/info` | `approval_id`, `author_id`, `author_role` (`AP`), `text` | Answers the question. Calls neither the graph nor a model |

- **Result of a run:** `status` is `FINISHED`, `WAITING_FOR_HUMAN` or `INTERRUPTED` (crashed, or still running), with `decision`, `hitl_reason`, `required_role`, `approval_id`, `bill`, `hold`, `hold_reason` (risk code, reason and evidence) and `error`.
- **Refusals** have a `code` and a `message`: `NOT_FOUND` (404), `WRONG_ROLE` (403), `ALREADY_DECIDED`, `WAITING_FOR_INFO`, `NO_OPEN_QUESTION` and `ALREADY_RUNNING` (409), `INVALID` (422). A crash is `CRASHED` (500) with the `thread_id`, so that the run can be continued.
- **One at a time:** two calls never run the same invoice at once, also not from different programs.
- **No login in v1.0:** the API trusts the names and roles that it is given. It therefore listens on localhost only.
