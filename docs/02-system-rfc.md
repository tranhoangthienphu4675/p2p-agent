# System RFC: Architecture, Advanced RAG & Stateful Orchestration

- **Version:** 1.0 (Frozen)
- **Databases:** Single PostgreSQL 16 container (`pgvector` enabled) with two logically isolated databases:
  - `odoo_db`: Owned exclusively by Odoo Community 18.0 (never queried directly by the AI Agent).
  - `agent_db`: Owned by `p2p-agent` (`policy_chunks`, LangGraph checkpoint tables, `idempotency_records`, `approval_requests`, `audit_logs`).

## 1. Five-Module Architecture & Responsibility Matrix
| Module | Code Path | Mode | Primary Responsibility |
| :--- | :--- | :--- | :--- |
| **M1. Extractor & Normalizer** | `src/agent/extractor.py` | Hybrid (AI + Pydantic) | Extract invoice JSON from image/PDF, detect risk notes in free text, map noisy line items & UoM to PO SKUs with confidence scores. Max 2 schema self-correction retries. |
| **M2. Odoo & MCP Gateway** | `src/mcp_odoo_server/` | 100% Deterministic | Wrap Odoo XML-RPC behind 4 Read + 2 Write MCP tools with strict input schemas, idempotency checks, and retry/timeout handling. |
| **M3. 3-Way Matching Engine** | `src/agent/matching.py` | 100% Deterministic | Reconcile `Invoice` vs. `PO` vs. summed `GRN(s)` using Python `Decimal` (`ROUND_HALF_UP`). Verify bank string, duplicate key, and split-invoice window. |
| **M4. Policy RAG Engine** | `src/agent/rag.py` | AI + Search | Structure-aware policy retrieval, hybrid ranking, temporal/department filtering, reranking, corrective query rewrite, and grounded clause citation. |
| **M5. Orchestrator & HITL** | `src/agent/graph.py` | Hybrid (State Graph + AI) | Execute stateful transitions, checkpoint state to `agent_db`, pause on approval/dispute gates, draft HITL briefs, resume upon signed human decision. |

## 2. Advanced Policy RAG Pipeline (Core Deep-Dive)
1. **Ingestion & Chunking:** Parse Markdown/PDF policy docs by structural heading and Markdown table boundary (never split an approval matrix table mid-row). Store parent-section reference for context expansion.
2. **Required Metadata Schema per Chunk:** `doc_id`, `clause_id`, `version`, `effective_from`, `effective_to`, `status` (`ACTIVE` | `EXPIRED`), `department` (`ALL` | `PROD` | `IT` | `FIN`), `policy_type` (`TOLERANCE` | `APPROVAL_MATRIX` | `SURCHARGE` | `FRAUD`).
3. **Pre-Retrieval Hard Filter:** Always filter `status = 'ACTIVE'` AND `effective_from <= invoice_date <= effective_to` AND `department IN ('ALL', po.department)` BEFORE scoring.
4. **Hybrid Retrieval + Fusion:** Execute parallel Dense Vector search (`pgvector` cosine) and Sparse Lexical search (`PostgreSQL tsvector` / BM25), fuse top-20 candidates via Reciprocal Rank Fusion (`RRF`, `k = 60`).
5. **Reranking:** Re-score fused candidates using a lightweight cross-encoder/API reranker; retain top-5 chunks (`Context@5`).
6. **Corrective RAG Loop (Max 2 Attempts):** If top rerank score falls below threshold or the returned clause lacks an explicit decision rule for the discrepancy type, rewrite query (e.g., expanding PO category + dollar tier) and re-run once. If still insufficient, fail safe to `PENDING_APPROVAL` with `INSUFFICIENT_POLICY_EVIDENCE`.
7. **Citation Contract:** Output must include verbatim `doc_id` + `clause_id` + short supporting excerpt; grounding check verifies every cited `clause_id` actually appeared in the retrieved context.

## 3. State Graph & HITL Transitions
Execution flows strictly as deterministic edges with bounded LLM nodes:
1. `INGEST_EXTRACT` -> Parse invoice (untrusted text isolated) + run injection pre-screen. If high-confidence injection -> branch to `HOLD_SECURITY` (`ESCALATED_FRAUD`).
2. `FETCH_ERP_CONTEXT` -> Call MCP Read tools (`get_vendor_profile`, `get_purchase_order`, `list_goods_receipts`, `list_existing_bills`). Missing PO -> fail safe to `PENDING_APPROVAL`.
3. `NORMALIZE_LINES` -> Semantic mapping & UoM conversion against PO lines. If line mapping confidence < `0.85` -> branch to `HITL_PAUSE`.
4. `DETERMINISTIC_MATCH` -> Pure Python `Decimal` matching:
   - Duplicate found -> `END_DUPLICATE` (`REJECTED_DUPLICATE`).
   - Bank account mismatch or bank-change note detected -> `HOLD_FRAUD` (`ESCALATED_FRAUD`).
   - Quantity billed > sum(done GRNs) -> `HOLD_DISPUTE` (`PENDING_DISPUTE`).
   - Exact match (variance == 0, no extra fee) -> `WRITE_DRAFT_BILL` (`AUTO_APPROVED`).
   - Variance/surcharge/split flag -> `POLICY_RAG`.
5. `POLICY_RAG` -> Retrieve active rules & approval tier.
   - Policy explicitly permits auto-approval -> `WRITE_DRAFT_BILL` (`AUTO_APPROVED`).
   - Policy requires human sign-off or evidence insufficient -> `HITL_PAUSE` (`PENDING_APPROVAL`).
6. `HITL_PAUSE` -> Persist checkpoint (`thread_id`) + write `approval_requests` row + output 1-page Approval Brief. Wait for `POST /approvals/{thread_id}` (`APPROVE` | `REJECT` | `REQUEST_INFO`).
7. `RESUME_AFTER_HITL` -> Validate approver role matches required tier from policy. `APPROVE` -> `WRITE_DRAFT_BILL`; `REJECT` -> `HOLD_DISPUTE`.
8. `AUDIT_FINALIZE` -> Append complete trace, tool calls, citations, latency, and token cost to `audit_logs`.

## 4. Runtime Limits & Pluggable LLM Layer
- Abstract all LLM calls behind `ModelProvider` (`extract_structured`, `normalize_items`, `rewrite_query`, `synthesize_brief`, `verify_grounding`) to swap providers without altering graph logic.
- Hard run caps per invoice: `max_graph_steps = 12`, `max_llm_calls = 8`, `max_tool_retries = 2` (exponential backoff on transient RPC errors).