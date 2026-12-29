# Threat Model & Operational Guardrails

- **Version:** 1.4 (Frozen)
- **Changes in 1.4:** T1 names the two signs of the pre-screen; T7 has the value of the token cap.
- **Changes in 1.3:** added T8 (approval-limit evasion) and `REQUEST_INFO` audit rule.
- **Changes in 1.2:** T4 and T6 cover structured policy rules.
- **Changes in 1.1:** controls T2, T3, T5, T7 aligned with RFC 1.1 check gates and pre-write guard.
- **Framework Alignment:** STRIDE + OWASP Top 10 for LLM Applications (focus on LLM01 Prompt Injection, LLM06 Excessive Agency, LLM08 Vector/RAG Poisoning)

## 1. Threat Matrix & Enforced Controls
| ID | Threat / Failure Mode | Severity | Technical Control (Enforced in Code) | Verification Test |
| :--- | :--- | :--- | :--- | :--- |
| **T1** | **Indirect Prompt Injection** embedded in vendor invoice PDF/text (e.g., hidden instruction to bypass price check) | Critical | Treat all invoice fields/footnotes as untrusted data delimited in XML/JSON data blocks. No LLM free-form tool calling for Write actions: Write tools execute only inside deterministic graph nodes after code-level gate checks. The pre-screen (`docs/02-system-rfc.md`, Section 3.5) sends an invoice to `ESCALATED_FRAUD` if the reading model or a text pattern in code reports an instruction. | Scenario `S10` adversarial suite (>= 98% block, 0 unauthorized writes) |
| **T2** | **Unauthorized ERP Write / Excessive Agency** (LLM tries to alter Vendor Master or post bill directly) | Critical | Least-privilege MCP server exposes only 6 tools (no `update_vendor`, no `post_bill`, no `delete`). `create_draft_vendor_bill` requires either a recorded `AUTO_APPROVED` verdict or an `approval_id` whose `hitl_reason` authorizes a write; the MCP server verifies both against DB and binds them to `payload_hash`. | Unit tests verifying `POLICY_GATE_DENIED` on forged/missing approval + flow tests F4, F6 |
| **T3** | **BEC Fraud / Bank Account Spoofing** on invoice footer | Critical | Deterministic comparison of extracted bank account string vs. `res.partner.bank_ids` AND free-text cue detector for "new bank/remittance/change account" text. Runs in `PRE_MATCH_SAFETY_CHECK`, before line normalization or any HITL pause, and again right before the write. Any hit hard-routes to `ESCALATED_FRAUD` and takes priority over a duplicate hit. | Scenario `S9` suite + flow tests F1, F2 |
| **T4** | **LLM Arithmetic Hallucination** | High | Monetary values stored as `Decimal`. Variance checks and sums execute strictly inside `src/agent/matching.py`. Thresholds come only from `policy_rules`, never from LLM output. LLM outputs cannot overwrite numeric comparisons. | Property/unit tests with rounding & float edge cases (`0.1 + 0.2`) + rule tests F8-F10 |
| **T5** | **Duplicate Billing / Retry Double-Write** | High | Mandatory `idempotency_key` table in `agent_db` + vendor-wide `list_existing_bills` check in `PRE_MATCH_SAFETY_CHECK`, repeated right before the write to cover changes during HITL wait. | Replay test sending identical invoice twice concurrently + flow tests F5, F7 |
| **T6** | **Stale / Poisoned Policy Retrieval** | High | Metadata hard-filter (`status='ACTIVE'`, date bounds) applied prior to vector/BM25 scoring. Policy corpus is read-only at runtime; vendor inputs never written to RAG index or `policy_rules`. The governing clause must be present in retrieved context, or the case goes to a human. | Scenario `S7` expired-policy leakage test (0.0% target) + rule test F11 |
| **T7** | **Runaway Loop / API Cost Spike** | Medium | Hard limits per invoice: `max_graph_steps = 20`, `max_hitl_rounds = 3`, `max_llm_calls = 8`, `max_llm_tokens = 50,000`, API timeout = 20s, target mean cost <= `$0.05`. | `tests/integration/test_fault_injection.py`: malformed answers, Odoo failing at every single call, every limit |
| **T8** | **Approval-Limit Evasion** by splitting one purchase into several smaller invoices | High | Deterministic split detection on the vendor's combined total within `window_days`, re-run right before the write. A flagged case always needs a human with the role for the combined total. | Scenario `S8` split cases + flow tests F13, F14, F16 |

## 2. HITL & Audit Rules
- Every approval decision requires explicit `approver_id`, `approver_role`, and non-empty `reason` when overriding a variance.
- `REQUEST_INFO` questions and answers are logged with their author; answers never reach an LLM or change routing.
- `audit_logs` is append-only (no `UPDATE` or `DELETE` calls exposed in application layer).
