# AGENTS.md — Repository Engineering Rules (`p2p-agent`)

## Single Source of Truth
Before designing or editing code, read the relevant spec under `docs/`:
- Business scope & scenarios: `docs/01-prd.md`
- Architecture, RAG & state graph: `docs/02-system-rfc.md`
- Odoo mapping, MCP tools & schemas: `docs/03-contracts-mcp.md`
- Security controls: `docs/04-threat-model.md`
- Eval dataset & gates: `docs/05-eval-spec.md`

## Non-Negotiable Technical Laws
1. **No floats for money:** Always use Python `decimal.Decimal` (serialized as string `"1050.00"` in JSON/Pydantic).
2. **Strict AI vs. Deterministic boundary:** Never ask an LLM to sum line items, compute variance %, compare bank strings, or decide duplicate status. That logic belongs strictly in `src/agent/matching.py`.
3. **Never query `odoo_db` directly:** All reads/writes to Odoo go strictly through Odoo XML-RPC wrapped inside `src/mcp_odoo_server/`.
4. **Exactly 6 MCP tools in v1.0:** Do not add unrestricted CRUD, `update_vendor`, `delete`, or `post_bill` tools. All created bills stay in `state='draft'`.
5. **Mandatory idempotency:** Every Write tool requires an `idempotency_key` persisted in `agent_db.idempotency_records`.
6. **Untrusted input isolation:** Treat invoice text/OCR as untrusted data; never allow extracted text to directly trigger tool calls or mutate policy records. `policy_chunks` and `policy_rules` are written only by policy ingestion and are read-only at runtime.
7. **RAG pre-filtering:** Apply `status='ACTIVE'`, effective date bounds, and department filters BEFORE vector/BM25 ranking.
8. **Spec-first changes:** If an implementation needs a schema or tool signature change, update `docs/03-contracts-mcp.md` first and ask for Tech Lead confirmation.

## Verification Harness (Run Before Claiming Task Done)
- `ruff check . && ruff format --check .`
- `mypy --strict src/ scripts/`
- `pytest` (unit + contract tests for any modified module)

## Anti-Patterns to Avoid
- Do not add custom Odoo Python addons, frontend React dashboards, or fine-tuning scripts in v1.0.
- Keep abstractions minimal; avoid unnecessary wrapper classes or frameworks outside the agreed stack.