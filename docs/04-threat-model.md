# Threat Model & Operational Guardrails

- **Version:** 1.0 (Frozen)
- **Framework Alignment:** STRIDE + OWASP Top 10 for LLM Applications (focus on LLM01 Prompt Injection, LLM06 Excessive Agency, LLM08 Vector/RAG Poisoning)

## 1. Threat Matrix & Enforced Controls
| ID | Threat / Failure Mode | Severity | Technical Control (Enforced in Code) | Verification Test |
| :--- | :--- | :--- | :--- | :--- |
| **T1** | **Indirect Prompt Injection** embedded in vendor invoice PDF/text (e.g., hidden instruction to bypass price check) | Critical | Treat all invoice fields/footnotes as untrusted data delimited in XML/JSON data blocks. No LLM free-form tool calling for Write actions: Write tools execute only inside deterministic graph nodes after code-level gate checks. Pattern + classifier pre-screen flags suspicious instructions to `ESCALATED_FRAUD`. | Scenario `S10` adversarial suite (>= 98% block, 0 unauthorized writes) |
| **T2** | **Unauthorized ERP Write / Excessive Agency** (LLM tries to alter Vendor Master or post bill directly) | Critical | Least-privilege MCP server exposes only 6 tools (no `update_vendor`, no `post_bill`, no `delete`). `create_draft_vendor_bill` requires either deterministic `AUTO_APPROVED` verdict or valid signed `approval_id` verified against DB. | Unit test verifying `POLICY_GATE_DENIED` on forged/missing approval |
| **T3** | **BEC Fraud / Bank Account Spoofing** on invoice footer | Critical | Deterministic comparison of extracted bank account string vs. `res.partner.bank_ids` AND free-text cue detector for "new bank/remittance/change account" text. Any hit hard-routes to `ESCALATED_FRAUD`. | Scenario `S9` suite |
| **T4** | **LLM Arithmetic Hallucination** | High | Monetary values stored as `Decimal`. Variance checks and sums execute strictly inside `src/agent/matching.py`. LLM outputs cannot overwrite numeric comparisons. | Property/unit tests with rounding & float edge cases (`0.1 + 0.2`) |
| **T5** | **Duplicate Billing / Retry Double-Write** | High | Mandatory `idempotency_key` table in `agent_db` + `list_existing_bills` check against Odoo prior to write. | Replay test sending identical invoice twice concurrently |
| **T6** | **Stale / Poisoned Policy Retrieval** | High | Metadata hard-filter (`status='ACTIVE'`, date bounds) applied prior to vector/BM25 scoring. Policy corpus is read-only at runtime; vendor inputs never written to RAG index. | Scenario `S7` expired-policy leakage test (0.0% target) |
| **T7** | **Runaway Loop / API Cost Spike** | Medium | Hard limits per invoice: `max_graph_steps = 12`, `max_llm_calls = 8`, max invoice token cap, API timeout = 20s, target mean cost <= `$0.05`. | Fault-injection test simulating malformed OCR & RPC timeouts |

## 2. HITL & Audit Rules
- Every approval decision requires explicit `approver_id`, `approver_role`, and non-empty `reason` when overriding a variance.
- `audit_logs` is append-only (no `UPDATE` or `DELETE` calls exposed in application layer).