# System RFC: Architecture, Advanced RAG & Stateful Orchestration

- **Version:** 1.14 (Frozen)
- **Changes in 1.14:** the model thinks at the level `low` instead of `medium` (Section 4).
- **Changes in 1.13:** only the free tier is used, so there is no stronger model to compare with (Section 4).
- **Changes in 1.12:** how the injection pre-screen works (Section 3.5); a cap on the tokens of one invoice (Section 4).
- **Changes in 1.11:** what the Approval Brief contains (Section 3.4); `verify_grounding` is done by code, not by a model (Section 4).
- **Changes in 1.10:** the check before the write is a step of its own, `PRE_WRITE_GUARD`, and also covers changed prices (Section 3.2); a confirmed mapping resumes at `FETCH_ERP_CONTEXT`, risk codes for rejected requests, and how a decision reaches the graph (Section 3.1).
- **Changes in 1.9:** an invoice in another currency than its order is a dispute (Section 3); role `AP` for requests that do not authorize a write (Section 3.1); every step writes its own audit row; one node places all payment holds (Section 3).
- **Changes in 1.8:** `DIRECTOR` decides when no approval matrix applies (Section 3.1); quantities are compared again before the write (Section 3.2).
- **Changes in 1.7:** what counts as a model call, call records and the development cache (Section 4).
- **Changes in 1.6:** one search per required rule with a question written in code; a missing governing clause is the only reason for a second search (no score threshold); citations quote the whole clause (Section 2).
- **Changes in 1.5:** one chunk per clause, embedding model and reranker chosen, exact vector search (Section 2).
- **Changes in 1.4:** details of matching and policy evaluation (Section 2.3).
- **Changes in 1.3:** split-invoice detection (Section 2.2) and `REQUEST_INFO` flow (Section 3.3).
- **Changes in 1.2:** structured policy rules evaluated in code (Section 2.1); `VENDOR_NOT_FOUND` HITL reason.
- **Changes in 1.1:** split safety checks from line matching, typed `hitl_reason`, pre-write guard, revised step limits.
- **Databases:** Single PostgreSQL 16 container (`pgvector` enabled) with two logically isolated databases:
  - `odoo_db`: Owned exclusively by Odoo Community 18.0 (never queried directly by the AI Agent).
  - `agent_db`: Owned by `p2p-agent` (`policy_chunks`, `policy_rules`, LangGraph checkpoint tables, `idempotency_records`, `approval_requests`, `decision_records`, `payment_holds`, `audit_logs`).

## 1. Five-Module Architecture & Responsibility Matrix
| Module | Code Path | Mode | Primary Responsibility |
| :--- | :--- | :--- | :--- |
| **M1. Extractor & Normalizer** | `src/agent/extractor.py` | Hybrid (AI + Pydantic) | Extract invoice JSON from image/PDF, detect risk notes in free text, map noisy line items & UoM to PO SKUs with confidence scores. Max 2 schema self-correction retries. |
| **M2. Odoo & MCP Gateway** | `src/mcp_odoo_server/` | 100% Deterministic | Wrap Odoo XML-RPC behind 4 Read + 2 Write MCP tools with strict input schemas, idempotency checks, and retry/timeout handling. |
| **M3. 3-Way Matching Engine** | `src/agent/matching.py` | 100% Deterministic | Reconcile `Invoice` vs. `PO` vs. summed `GRN(s)` using Python `Decimal` (`ROUND_HALF_UP`). Evaluate variances against structured policy rules. Verify bank string, duplicate key, and split-invoice window. |
| **M4. Policy RAG Engine** | `src/agent/rag.py` | AI + Search | Structure-aware policy retrieval, hybrid ranking, temporal/department filtering, reranking, corrective query rewrite, and grounded clause citation. |
| **M5. Orchestrator & HITL** | `src/agent/graph.py` | Hybrid (State Graph + AI) | Execute stateful transitions, checkpoint state to `agent_db`, pause on approval/dispute gates, draft HITL briefs, resume upon signed human decision. |

## 2. Advanced Policy RAG Pipeline (Core Deep-Dive)
**Division of labor:** RAG finds and cites the clause that applies; code reads the numbers from `policy_rules` and compares them. No LLM output ever supplies a threshold, tier, or comparison result.

1. **Ingestion & Chunking:** Parse Markdown/PDF policy docs by structural heading and Markdown table boundary (never split an approval matrix table mid-row). One clause is one chunk. Store parent-section reference for context expansion.
2. **Required Metadata Schema per Chunk:** `doc_id`, `clause_id`, `version`, `effective_from`, `effective_to`, `status` (`ACTIVE` | `EXPIRED`), `department` (`ALL` | `PROD` | `IT` | `FIN`), `policy_type` (`TOLERANCE` | `APPROVAL_MATRIX` | `SURCHARGE` | `SPLIT` | `FRAUD`, or null for a clause that sets no rule).
3. **Pre-Retrieval Hard Filter:** Always filter `status = 'ACTIVE'` AND `effective_from <= invoice_date <= effective_to` AND `department IN ('ALL', po.department)` BEFORE scoring.
4. **Hybrid Retrieval + Fusion:** Execute parallel Dense Vector search (`pgvector` cosine, exact, with `BAAI/bge-small-en-v1.5` embeddings) and Sparse Lexical search (`PostgreSQL tsvector`, clauses with any word of the question, ordered by `ts_rank`), fuse top-20 candidates via Reciprocal Rank Fusion (`RRF`, `k = 60`).
5. **Reranking:** Re-score fused candidates using a lightweight cross-encoder (`Xenova/ms-marco-MiniLM-L-6-v2`); retain top-5 chunks (`Context@5`). Both models run locally on the CPU through `fastembed`, so the search sends no data to an outside service.
6. **Corrective RAG Loop (Max 2 Attempts):** Retrieval runs once per required rule (Section 2.3), with a fixed question per rule type that names the PO department. The question contains no text from the invoice. If the governing clause (Section 2.1) is missing from the `Context@5` of its own search, rewrite the question and re-run once for all missing clauses, with a single LLM rewrite call per invoice. If still missing, fail safe to `PENDING_APPROVAL` with `INSUFFICIENT_POLICY_EVIDENCE`.
   - No search runs for a rule type without exactly one governing rule, because there is no clause to find.
   - There is no threshold on the rerank score: measured on the policy corpus, the scores of correct and wrong results overlap.
7. **Citation Contract:** Output must include verbatim `doc_id` + `clause_id` + supporting excerpt; grounding check verifies that every cited clause actually appeared in the retrieved context and contains the excerpt. Citations made by code quote the whole clause, so no condition is left out; clauses are short.

### 2.1 Structured Policy Rules
- **Source:** Each decision clause in `data/policies/` carries a human-written YAML rule block next to its text. Ingestion stores it in `agent_db.policy_rules`, and fails if a number in the rule does not appear in the clause text.
- **Governing rule:** For each required rule type, code applies the same hard filter as step 3 and prefers a department-specific rule over `ALL`. Exactly one rule must remain; zero or several -> `INSUFFICIENT_POLICY_EVIDENCE`.
- **Evidence check:** The governing rule's clause must appear in the `Context@5` of its own search. This prevents auto-approval on a general rule when retrieval missed a stricter department addendum.
- **Evaluation** (`evaluate_policy` in `src/agent/matching.py`, pure function, inclusive limits):

| Rule type | Passes when |
| :--- | :--- |
| `TOLERANCE` | **Every** line has unit price variance <= `max_pct` **and** the sum of absolute line variances <= `max_abs`. Lines never offset each other; price decreases count the same as increases. |
| `SURCHARGE` | Surcharge type matches, amount <= `max_amount`, and the PO is urgent if `requires_urgent`. Surcharges are excluded from the price variance. |
| `APPROVAL_MATRIX` | Not a pass/fail rule: selects `required_role` by invoice total (combined total if the split flag is set), with tiers as `min_amount <= total < max_amount`. No matching tier -> `INSUFFICIENT_POLICY_EVIDENCE`. |

- All applicable rules must pass for `AUTO_APPROVED`; otherwise `VARIANCE_APPROVAL`. A suspected split invoice always needs human approval.
- Compare with unrounded `Decimal` values (`abs(inv - po) * 100 <= max_pct * po`); round only for display. A PO unit price of zero never passes.

### 2.2 Split-Invoice Detection
Pure Python in `src/agent/matching.py`, using the governing `SPLIT` and `APPROVAL_MATRIX` rules read directly from `policy_rules`:
1. Collect the vendor's other non-cancelled bills, on any PO, whose `invoice_date` is within `window_days` of the current invoice date (before or after, inclusive).
2. Combined total = current invoice total + sum of those bills.
3. Set the split flag if the combined total falls in a higher approval tier than the current invoice and every collected bill do on their own.

If either rule is missing or ambiguous, route to `POLICY_RAG`, which ends in `INSUFFICIENT_POLICY_EVIDENCE`. The brief lists the related bills. Known limitation: vendors with frequent legitimate invoices may be flagged; tune `window_days` in the policy, not in code.

### 2.3 Matching Details
- **Quantities** are compared per product, because receipts name the product and not the order line: all invoice lines of a product, plus the quantity on earlier bills (`qty_invoiced`, at least zero), against all its done receipts. Otherwise the same goods could be billed again under a new invoice number. Receipts in another unit than the order, or without a SKU, do not count, so the invoice ends in `HOLD_DISPUTE`.
- **Printed total:** line amounts are rounded to cents with `ROUND_HALF_UP`, then added up with the surcharges. If the printed total differs, the invoice is not an exact match and `evaluate_policy` returns `VARIANCE_APPROVAL`. The higher of the two totals selects the approval tier.
- **Surcharges** of one type are added up before the comparison with `max_amount`. The governing `SURCHARGE` rule is chosen among the rules of that surcharge type; if there is none, the result is `INSUFFICIENT_POLICY_EVIDENCE`.
- **Required rule types in `POLICY_RAG`:** always `APPROVAL_MATRIX`; `TOLERANCE` with a price variance; `SURCHARGE` with a surcharge; `SPLIT` with a split flag or if the split check had no rules.
- **Clause identity:** the evidence check compares `doc_id` and `clause_id`, because an addendum may reuse the clause numbers of the general policy.
- **Split detection** counts vendor bills without an invoice date as inside the window.

## 3. State Graph & HITL Transitions
Execution flows strictly as deterministic edges with bounded LLM nodes:
1. `INGEST_EXTRACT` -> Parse invoice (untrusted text isolated) + run injection pre-screen (Section 3.5). On a hit -> branch to `HOLD_SECURITY` (`ESCALATED_FRAUD`).
2. `FETCH_ERP_CONTEXT` -> Call MCP Read tools (`get_vendor_profile`, `get_purchase_order`, `list_goods_receipts`, `list_existing_bills`). A missing PO does not skip the next gate.
3. `PRE_MATCH_SAFETY_CHECK` -> Header-level checks in pure Python (`src/agent/matching.py`), before any line normalization. Run **all** checks first, then branch on the highest-priority hit:
   1. Bank account mismatch, bank-change note detected, or invoice vendor differs from PO vendor -> `HOLD_FRAUD` (`ESCALATED_FRAUD`).
   2. Normalized `invoice_ref` already billed for this vendor, on any PO -> `END_DUPLICATE` (`REJECTED_DUPLICATE`).
   3. Vendor not found, vendor inactive, or PO missing (first match in this order) -> `HITL_PAUSE` (`VENDOR_NOT_FOUND` | `VENDOR_INACTIVE` | `MISSING_PO`). With no vendor record, only the bank-change note check can run, so `safety_checks_passed` stays `False`.
   4. Invoice currency differs from the order currency -> `HOLD_DISPUTE` (`PENDING_DISPUTE`). Amounts are never converted.
   - No hit -> set `safety_checks_passed = True`. If the invoice shows no bank account, record `bank_check = NOT_PRESENT` in the audit log and continue.
4. `NORMALIZE_LINES` -> Semantic mapping & UoM conversion against PO lines. If line mapping confidence < `0.85` -> `HITL_PAUSE` (`LINE_MAPPING_CONFIRM`).
5. `DETERMINISTIC_MATCH` -> Pure Python `Decimal` matching of lines and totals, evaluated in this order; sets `match_completed = True`:
   - Quantity billed, including earlier bills > sum(done GRNs) -> `HOLD_DISPUTE` (`PENDING_DISPUTE`).
   - Variance/surcharge/split flag -> `POLICY_RAG`.
   - Exact match (variance == 0, no extra fee, no split flag) -> `PRE_WRITE_GUARD` (`AUTO_APPROVED`).
6. `POLICY_RAG` -> Retrieve governing clauses, then call `evaluate_policy` (Section 2.1).
   - All applicable rules pass -> `PRE_WRITE_GUARD` (`AUTO_APPROVED`).
   - Any rule fails, or split flag set -> `HITL_PAUSE` (`VARIANCE_APPROVAL`).
   - Evidence insufficient -> `HITL_PAUSE` (`INSUFFICIENT_POLICY_EVIDENCE`).
7. `HITL_PAUSE` -> Decision label `PENDING_APPROVAL`. Persist checkpoint (`thread_id`) + write one `approval_requests` row carrying `hitl_reason` + output 1-page Approval Brief. Wait for `POST /approvals/{thread_id}` (`APPROVE` | `REJECT` | `REQUEST_INFO`).
8. `RESUME_AFTER_HITL` -> Validate approver role, then route by `hitl_reason` (Section 3.1). `REQUEST_INFO` does not resume the graph (Section 3.3).
9. `PRE_WRITE_GUARD` -> Check everything again (Section 3.2), then `WRITE_DRAFT_BILL` -> Call `create_draft_vendor_bill`.
   - The bill uses order units: quantity times, and price divided by, the pieces per unit. If that needs more than two decimals, the run stops without a decision.
10. `AUDIT_FINALIZE` -> Append the final row to `audit_logs`: decision, bill or hold, error, number of steps and model calls, total cost. Runs on every path, including when a runtime limit is hit.

- **Holds:** the node `PLACE_HOLD` carries out `HOLD_SECURITY`, `HOLD_FRAUD` and `HOLD_DISPUTE`. The risk code is `PROMPT_INJECTION` for a hit of the pre-screen, `BANK_CHANGE_RISK` for a fraud hit, `QTY_OVERBILLING` for too many goods, and `PRICE_DISPUTE` for another currency.
- **Audit trail:** every step appends its own row when it ends, with its result, model calls, tokens, latency and a digest of its input. So a run that crashes or waits for a human is on record too.
- **Expected failures** (no usable model answer, a refused or failed tool call, a runtime limit) set `error` in the state and go to `AUDIT_FINALIZE`. A run with an `error` needs a human, also if it has a decision.

### 3.1 HITL Reasons & Resume Targets
| `hitl_reason` | Human action (`APPROVE`) | Resume target | Authorizes a write? |
| :--- | :--- | :--- | :---: |
| `LINE_MAPPING_CONFIRM` | Confirm or correct SKU/UoM mapping (existing PO lines only) | `FETCH_ERP_CONTEXT` | No |
| `MISSING_PO` | Supply the PO number | `FETCH_ERP_CONTEXT` | No |
| `VENDOR_NOT_FOUND` | Create or link the vendor in Odoo, then confirm | `FETCH_ERP_CONTEXT` | No |
| `VENDOR_INACTIVE` | Reactivate the vendor in Odoo, then confirm | `FETCH_ERP_CONTEXT` | No |
| `VARIANCE_APPROVAL` | Approve with the role required by policy | `PRE_WRITE_GUARD` | **Yes** |
| `INSUFFICIENT_POLICY_EVIDENCE` | Approve with the highest role of the approval matrix, or `DIRECTOR` if no matrix applies (e.g., the invoice date is outside all policies) | `PRE_WRITE_GUARD` | **Yes** |

- **Who decides:** a request that does not authorize a write has `required_role = AP` (accounts payable). `MANAGER` and `DIRECTOR` may answer it too. A request that authorizes a write needs exactly the role from the policy.
- **An answer** names the request (`approval_id`), so nobody approves a newer request than the one they read. `APPROVE` of a request that authorizes a write and every `REJECT` need a reason. A mapping answer must give the order line and factor of every line that is not confirmed yet.
- **How it reaches the graph:** the answer is checked and stored first, in one transaction with its audit row. Then the paused run is continued and reads it from there. Continuing a run without an answer changes nothing.
- `REJECT` -> `HOLD_DISPUTE`, except `MISSING_PO`, `VENDOR_NOT_FOUND`, and `VENDOR_INACTIVE`, which go to `AUDIT_FINALIZE` with no Odoo write. The risk code of the hold is `LINE_MISMATCH` for a mapping, `SPLIT_INVOICE` if the split flag is the only problem, and `PRICE_DISPUTE` otherwise.
- Resuming at `FETCH_ERP_CONTEXT` clears both `safety_checks_passed` and `match_completed`: a wait can take days, so everything is read and checked again. Confirmed line mappings stay if their order lines still exist, so the model is not asked again.
- After an approval the decision label stays `PENDING_APPROVAL`; the final audit row shows the approval and the bill.

### 3.2 Pre-Write Guard
`PRE_WRITE_GUARD` lets a bill pass to `WRITE_DRAFT_BILL` only if **all** conditions hold:
1. `safety_checks_passed == True` and `match_completed == True`.
2. The recorded verdict is `AUTO_APPROVED`, or an approved request exists whose `hitl_reason` authorizes a write. A completed match alone is never sufficient.
3. Vendor, order, receipts and existing bills are re-read from Odoo, and the bank, duplicate and quantity checks pass again. New hits route as in `PRE_MATCH_SAFETY_CHECK`.
4. Prices are compared and split detection is re-run on the same data. If the quantity check of condition 3 fails, an order price changed, or there is a split flag with other related bills than before, the decision no longer holds: return to `DETERMINISTIC_MATCH`, which ends in `HOLD_DISPUTE` or, if a human is needed, in a new request.

The guard is a separate step because a crashed step runs again. If the bill was already created, a repeated guard would take it for a duplicate; a repeated `WRITE_DRAFT_BILL` gets the same bill back from the server.

The MCP server independently enforces condition 2 and the quantity check of condition 3 (`docs/03-contracts-mcp.md`, Section 2). Only the server can compare quantities safely, because it handles the bills of one order one after the other.

### 3.3 Requesting More Information
`REQUEST_INFO` is handled by the API layer while the graph stays paused:
1. The approver submits a non-empty question. The request moves from `PENDING` to `INFO_REQUESTED`.
2. An AP user answers through `POST /approvals/{thread_id}/info`. The question and answer are appended to the request and to `audit_logs`, and the status returns to `PENDING`.
3. The approver then decides `APPROVE` or `REJECT`, or asks again.

- Answers are notes for the approver only: they are never sent to an LLM and never change amounts, mappings, or routing.
- `APPROVE` is refused while the status is `INFO_REQUESTED`; `REJECT` is always allowed.
- If the invoice itself must change, the approver uses `REJECT` and the vendor submits a corrected invoice.
- These exchanges use no graph steps and do not count toward `max_hitl_rounds`.

### 3.4 Approval Brief
- **Written by code:** the question to decide, the open points with their amounts, the related bills, and the policy clauses, quoted in full. The brief is complete without a model.
- **Written by the model** (`synthesize_brief`): a summary of two or three sentences on top, only for requests that authorize a write. It receives the open points and clauses, and no text from the invoice, so an instruction hidden in an invoice cannot reach the approver this way.
- **Grounding check:** code drops the summary if it contains a number that is not in its input. It is also left out if the model gives no usable answer or no call is left. A missing summary never stops a request.

### 3.5 Injection Pre-Screen
Runs in `INGEST_EXTRACT`, right after the invoice is read, in `src/agent/guardrails.py`. It is an alarm, not the protection: a hidden instruction cannot approve anything, because code decides and the MCP server checks every write.
- **Two independent signs, and either one is enough:** the model answers in the same call whether any text tries to steer the processing (`steers_processing`), and code searches all text of the invoice for typical wording. The code knows English only; the model covers other languages. Code alone is not enough either: an instruction can make the model leave the sentence out.
- **A hit** ends in `HOLD_SECURITY` before any look into Odoo. The hold is stored in `agent_db.payment_holds` without an order, and the vendor key is the `thread_id`.
- **A false alarm** has to be handled by accounts payable outside the workflow, because v1.0 cannot release a hold.

## 4. Runtime Limits & Pluggable LLM Layer
- Abstract all LLM calls behind `ModelProvider` (`extract_structured`, `normalize_items`, `rewrite_query`, `synthesize_brief`) to swap providers without altering graph logic. `verify_grounding` is plain code: it compares citations and numbers with the source.
- Hard run caps per invoice: `max_graph_steps = 20`, `max_hitl_rounds = 3`, `max_llm_calls = 8`, `max_llm_tokens = 50,000` (input and output of all calls), `max_tool_retries = 2` (exponential backoff on transient RPC errors).
- Counters live in the checkpointed graph state, so resuming after HITL does not reset them. Hitting a cap stops the run without an ERP bill write and goes to `AUDIT_FINALIZE`.
- `ModelProvider` refuses a call once `max_llm_calls` or `max_llm_tokens` is used up, before sending it. The size of an answer is known only afterwards, so a single very long document can go over the token cap once, but nothing is sent after it. An invoice normally needs about 2,000 tokens. Failed calls, self-correction retries and answers in a wrong form count too.
- The default model is `gemini-3.5-flash-lite` with the thinking level `low`, and `minimal` for the summary of the brief. `medium` got one more of the 80 golden invoices right, and had a median time of 10.7 instead of 7.1 seconds (`benchmarks/README.md`, Ablation 4). Only models that the free tier offers for a full evaluation are used: `gemini-3.5-flash-lite` allows 15 requests per minute and 500 per day, stronger models such as `gemini-helium` only 20 per day.
- If the model gives no usable rewrite of the policy questions (Section 2, step 6), the evidence stays missing and a human decides.
- Within one call, a rate limit or server error is tried again up to 2 times, but no attempt starts later than 20 s after the first one. A timeout (20 s for each attempt) is not tried again. A rejected key or request is a setup error and stops the program.
- Every call is recorded with its task, model, status, tokens, latency and cost in USD.
- Instructions are fixed in code. Untrusted text is passed to the provider as separate data, never inside the instructions.
- Answers can be cached on disk for development. The cache is off by default, and a cached call counts like the original one, with its tokens, latency and cost.
