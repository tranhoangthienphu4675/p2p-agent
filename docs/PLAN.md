# Execution Plan & Task Roadmap (`p2p-agent` v1.0)

- **Aligned Spec Versions:** PRD 1.1, RFC 1.14, contracts 1.15, threat model 1.4, eval spec 1.11
- **Workflow:** Spec-Driven Development — 1 PR per milestone, verified by `ruff`, `mypy --strict src/`, and `pytest` before merge.
- **Role Split:** Tech Lead (design, PR review, ground-truth audit) + Coding Agent (implementation per spec).

---

## High-Level Stage-Gate Summary

| Phase | Goal | PRs | LLM API Needed? | Primary Exit Gate |
| :--- | :--- | :---: | :---: | :--- |
| **G0** | Specification Freeze | Done | No | Spec `v1.3` committed & tagged `g0-spec-freeze` |
| **G1** | Infra, Odoo 18, Seeding & MCP Gateway | PR 1 – PR 4 | **No (0 calls)** | 6 MCP tools pass contract/integration tests on live Odoo + `agent_db` |
| **G2** | Matching, Advanced RAG, Extractor & HITL | PR 5 – PR 8 | Minimal (cached/free) | E2E happy path, variance + HITL (`REQUEST_INFO` + approve), and fraud hold work |
| **G3** | Security, 80-Case Golden Eval & Ablations | PR 9 – PR 12 | Free Tier (rate-limited) | `F1–F18` 100% pass + all 11 KPI Release Gates met + 4 ablations logged |
| **G4** | Packaging, Docs & Portfolio Release | PR 13 | Smoke test only | Clean one-command setup, benchmark `README.md`, 3-min demo, tag `v1.0.0` |

---

## Phase G0 — Specification Freeze (Completed)

**Status:** Frozen at `v1.3`

- [x] Freeze `docs/01-prd.md` (scope, non-goals, S1–S10, 11 Release Gate KPIs).
- [x] Freeze `docs/02-system-rfc.md` v1.3 (5 modules, 7-step RAG + `policy_rules`, split detection, 10-node State Graph, typed `hitl_reason`, `REQUEST_INFO` API side-loop, 4-point Pre-Write Guard, runtime caps).
- [x] Freeze `docs/03-contracts-mcp.md` v1.3 (Odoo 18 mapping, 6 MCP tools, MCP `payload_hash` write authz, 7 `agent_db` tables).
- [x] Freeze `docs/04-threat-model.md` v1.3 (T1–T8 security & operational controls).
- [x] Freeze `docs/05-eval-spec.md` v1.3 (80-case FATURA stratification, 4 ablations, `F1–F16` control-flow & policy rule tests).
- [x] Freeze `docs/adr/ADR-001.md`, `AGENTS.md`, and `CLAUDE.md`.
- [x] **G0 Final Patch (5 min before G1):**
  - [x] Make `po_number: str | None = None` in `place_payment_hold` (`docs/03-contracts-mcp.md`) so early `HOLD_SECURITY` / fake-PO `HOLD_FRAUD` calls persist safely in `agent_db`.
  - [x] Allow `vendor_key` fallback to `thread_id` in `place_payment_hold` idempotency key when `vendor_id` is unresolved.
  - [x] Sync `AGENTS.md` with `policy_rules` read-only runtime law.
  - [x] Commit & tag `g0-spec-freeze`, then branch `feat/g1-infra-mcp`.

---

## Phase G1 — Infrastructure, Odoo 18, Reverse Seeding & MCP Gateway

**Target Duration:** 1–2 weeks | **LLM Calls:** `0`

### PR 1: Python Project Skeleton & Verification Harness
- [x] Create `pyproject.toml` (Python 3.11+, `pydantic`, `psycopg[binary]`, `pgvector`, `fastapi`, `uvicorn`, `mcp`, `langgraph`, `langgraph-checkpoint-postgres`, `ruff`, `mypy`, `pytest`).
- [x] Create `.env.example` (Odoo URL/DB/user/password, Postgres `agent_db` DSN, LLM provider key placeholders).
- [x] Initialize `.venv` inside WSL2 Ubuntu and create package layout under `src/` (`mcp_odoo_server/`, `agent/`, `api/`, `shared/`).
- [x] Implement shared Pydantic base models and strict `Decimal` money serializer (`src/shared/types.py`, rejecting `float`).
- [x] Add smoke unit test and verify `ruff check .`, `ruff format --check .`, `mypy --strict src/`, and `pytest` all pass.

### PR 2: Docker Compose (Odoo 18.0 + PostgreSQL 16 `pgvector`) & `agent_db` Schema
- [x] Write `docker-compose.yml` running `odoo:18.0` and `pgvector/pgvector:pg16` with isolated volumes and healthchecks.
- [x] Write Postgres init script creating two logically isolated databases: `odoo_db` and `agent_db` (with `CREATE EXTENSION vector;`).
- [x] Write SQL migration (`scripts/init_agent_db.sql`) for all `agent_db` tables per `docs/03-contracts-mcp.md` v1.4:
  - `policy_chunks` (with `tsvector` index; no `vector` index, see `docs/03-contracts-mcp.md` Section 4)
  - `policy_rules` (read-only at runtime)
  - `idempotency_records`
  - `approval_requests` (`PENDING | INFO_REQUESTED | DECIDED`, `info_notes JSONB`, partial unique index: at most 1 non-`DECIDED` row per `thread_id`)
  - `decision_records` (`rule_ids`, `payload_hash`)
  - `payment_holds` (hold details, one row per hold idempotency key)
  - `audit_logs` (append-only)
- [x] Boot stack via `docker compose up -d`, initialize Odoo at `http://localhost:8069`, install **Purchase**, **Inventory**, and **Invoicing** apps, and verify XML-RPC auth from Python.

### PR 3: Initial FATURA Sample (10 Cases) & Reverse Seeding Script
- [x] Select 10 representative FATURA / FATURA2 invoice pairs (image + JSON) covering S1–S5, S8a, S9 and document ground truth in `data/golden/manifest.json`.
- [x] Implement the invoice image patching tool (`src/golden/`, `docs/05-eval-spec.md` Section 1.1).
- [x] Implement `scripts/seed_fatura_to_odoo.py` via Odoo XML-RPC:
  - Create/upsert Vendors (`res.partner` with verified `bank_ids`, `vat`, `supplier_rank`, `active`).
  - Create Products & Purchase Orders (`purchase.order`, `purchase.order.line`, structured `note` tag for `department` & `is_urgent`).
  - Confirm POs and validate incoming Goods Receipts (`stock.picking` in `state='done'`, supporting partial/multi-GRN splits).
  - Support controlled perturbations (price variance, qty short-receipt, duplicate pre-existing bill, bank mismatch; inactive vendor waits for a case that needs it).
  - Ensure script is safely re-runnable / resettable for repeatable testing.
- [x] Visually verify seeded Vendors, POs, and GRNs in Odoo Web UI (`localhost:8069`).

### PR 4: Module 2 — MCP Odoo Server (6 Tools) & Contract Tests
- [x] Build typed Odoo XML-RPC client (`src/mcp_odoo_server/odoo_client.py`) with timeouts and exponential backoff (`max_tool_retries = 2`).
- [x] Implement 4 autonomous Read tools:
  - `get_vendor_profile`
  - `get_purchase_order`
  - `list_goods_receipts`
  - `list_existing_bills` (supporting `po_number=None` for vendor-wide duplicate & split checks)
- [x] Implement 2 strictly gated Write tools:
  - `create_draft_vendor_bill`: recompute canonical `payload_hash`, verify `decision_records` (`AUTO_APPROVED`) or `approval_requests` (`APPROVE` + write-authorizing `hitl_reason`) in `agent_db`, enforce `idempotency_records`, create Odoo `account.move` strictly in `state='draft'`.
  - `place_payment_hold`: enforce `idempotency_records`, post chatter `mail.message` + `mail.activity` on `purchase.order` when PO exists, and persist hold record in `agent_db.payment_holds`.
- [x] Implement all 7 standard error codes (`VENDOR_NOT_FOUND`, `PO_NOT_FOUND`, `INVALID_AMOUNT_FORMAT`, `IDEMPOTENCY_CONFLICT`, `POLICY_GATE_DENIED`, `ODOO_RPC_TIMEOUT`, `ODOO_RPC_ERROR`).
- [x] Write unit + live integration tests (`tests/unit/test_mcp_contracts.py`, `tests/integration/test_odoo_mcp.py`), explicitly passing **F4** (non-write HITL approval rejected), **F6** (modified lines rejected via `payload_hash`), and concurrent idempotency replay (`replayed=true`).

**G1 Exit Gate:** `docker compose up` healthy + 10 seeded cases visible in Odoo + all 6 MCP tools & contract tests green + `ruff`/`mypy`/`pytest` green.

---

## Phase G2 — Core Agentic Pipeline (Matching, Advanced RAG, Extractor, HITL)

**Target Duration:** 2 weeks | **Focus:** ~80% of AI Engineering depth

### PR 5: Module 3 — Deterministic Matching, Policy Evaluation & Split Detection (`src/agent/matching.py`)
- [x] Implement `PRE_MATCH_SAFETY_CHECK` (pure Python, run all checks then branch by priority):
  1. Bank account mismatch / bank-change note / invoice vendor != PO vendor -> `ESCALATED_FRAUD`
  2. Normalized `invoice_ref` duplicate for vendor on any PO -> `REJECTED_DUPLICATE`
  3. `VENDOR_NOT_FOUND` -> `VENDOR_INACTIVE` -> `MISSING_PO` -> `HITL_PAUSE`
  4. Handle `bank_check = NOT_PRESENT` audit logging when no bank appears on invoice.
- [x] Implement `DETERMINISTIC_MATCH`: exact `Decimal` math, multi-GRN quantity aggregation, qty over-billing -> `PENDING_DISPUTE`, unrounded cross-multiplied comparisons (`abs(inv - po) * 100 <= max_pct * po`), zero-price PO guard.
- [x] Implement `evaluate_policy` reading strictly from `policy_rules`:
  - `TOLERANCE` (per-line % AND sum of absolute line variances; no negative/positive offsetting)
  - `SURCHARGE` (type, `max_amount`, `requires_urgent`; excluded from price variance)
  - `APPROVAL_MATRIX` (`min_amount <= total < max_amount`, using combined total when split flag set)
- [x] Implement `SPLIT` detection (`window_days` inclusive across vendor's non-cancelled bills on any PO).
- [x] Write thorough property & unit tests covering **F1, F2, F7-F14** + float edge cases.

### PR 6: Policy Corpus, Ingestion & Module 4 — Advanced Policy RAG (`src/agent/rag.py`)
- [x] Author realistic policy documents in `data/policies/` adapted from Stanford Ch. 5.1.1 / Open University formats:
  - Active 2026 General Procurement Policy (Tolerance, Surcharge, Split, Fraud, Approval Matrix table)
  - Active 2026 Department Addenda (`IT`, `PROD`) with stricter rules
  - Expired 2024 & 2025 Policies (intentionally conflicting tolerances, `status='EXPIRED'`)
  - Embedded human-written YAML rule block next to every decision clause.
- [x] Build ingestion script (`scripts/ingest_policies.py`):
  - Structure-aware chunking preserving headings and complete Markdown tables (never split mid-row) + parent-section reference.
  - Validate YAML rule blocks with Pydantic; fail ingestion if any number in YAML does not appear in the clause text.
  - Populate `policy_chunks` (embeddings + `tsvector` + metadata) and `policy_rules`.
- [x] Implement `src/agent/rag.py`:
  - Pre-retrieval SQL hard filter (`status='ACTIVE'`, `effective_from <= invoice_date <= effective_to`, `department IN ('ALL', po.department)`).
  - Parallel Dense (`pgvector` cosine) + Sparse (`tsvector`/BM25) search fused with `RRF (k=60)`.
  - Cross-encoder / lightweight reranker retaining top-5 (`Context@5`).
  - Corrective RAG loop (max 2 attempts, max 1 LLM query rewrite per invoice across missing `policy_type`s).
  - Governing rule resolution (prefer department over `ALL`; require exactly 1 rule AND its `clause_id` present in `Context@5` -> test **F11**).
  - Verbatim citation contract + grounding verification.
- [x] Write RAG unit & retrieval tests (zero expired leakage, table integrity, dept override, Recall@5 of 20 free questions).

### PR 7: `ModelProvider` Abstraction & Module 1 — Extractor & Normalizer
- [x] Implement `src/agent/providers.py` defining `ModelProvider` interface (`extract_structured`, `normalize_items`, `rewrite_query`) with token & latency accounting:
  - `FakeModelProvider` (deterministic responses for `pytest`, 0 cost)
  - `GeminiProvider` (Google AI Studio free tier with rate-limit backoff)
  - Optional secondary provider (`OpenRouterProvider` / `GroqProvider`) for G3 ablation: left to PR 12
  - Local disk response cache for extracted invoices during dev/iteration.
- [x] Implement `src/agent/extractor.py`:
  - Multimodal/OCR invoice extraction into Pydantic `InvoiceSchema` (decimal strings only) with max 2 schema self-correction retries.
  - Free-text note extraction (bank-change cues, surcharge descriptions).
  - Semantic SKU & UoM normalizer against PO lines returning per-line confidence score (below `0.85` -> `LINE_MAPPING_CONFIRM`).
- [x] Verify extraction & normalization on the 10-case FATURA sample (`scripts/check_extraction.py`, `check_mapping.py`, `check_decisions.py`).

### PR 8: Module 5 — LangGraph State Machine, HITL & FastAPI/CLI (`src/agent/graph.py`, `src/api/`)
- [x] Build the workflow for the automatic paths in `src/agent/graph.py` (bill, hold, duplicate), with the state in `agent_db` and `AUTO_APPROVED` in `decision_records`. An invoice in another currency than its order is a dispute (**F18**).
- [x] Complete the LangGraph workflow (`HITL_PAUSE`, `RESUME_AFTER_HITL`) backed by `langgraph-checkpoint-postgres` in `agent_db`:
  - `INGEST_EXTRACT` -> `FETCH_ERP_CONTEXT` -> `PRE_MATCH_SAFETY_CHECK` -> `NORMALIZE_LINES` -> `DETERMINISTIC_MATCH` -> `POLICY_RAG` -> `HITL_PAUSE` -> `RESUME_AFTER_HITL` -> `PRE_WRITE_GUARD` -> `WRITE_DRAFT_BILL` -> `AUDIT_FINALIZE`.
- [x] Write the Approval Brief (`src/agent/brief.py`): points and clauses by code, a summary by `synthesize_brief`, checked by `verify_grounding` in code.
- [x] Store the approver's answer with role and reason checks (`src/agent/approvals.py`), and continue the paused run from it.
- [x] Implement typed `hitl_reason` resume routing (Section 3.1) and flag resets (`safety_checks_passed`, `match_completed`).
- [x] Implement 4-point **Pre-Write Guard** (Section 3.2): both flags true, authz check, re-read Odoo bank/duplicate check (**F5**), re-run split check (**F16**).
- [x] Compare quantities again inside `create_draft_vendor_bill`, one bill per order at a time (**F17**), and let `DIRECTOR` decide when no approval matrix applies.
- [x] Enforce checkpointed runtime caps `max_graph_steps=20` and `max_llm_calls=8`, routing cap hits cleanly to `AUDIT_FINALIZE`.
- [x] Enforce `max_hitl_rounds=3` in the same way.
- [x] Build FastAPI endpoints & CLI helper (`src/api/`, `docs/03-contracts-mcp.md` Section 6):
  - `POST /invoices` (submit invoice file), `GET /invoices/{thread_id}` (result), `POST /invoices/{thread_id}/continue` (after a crash)
  - `GET /approvals` & `GET /approvals/{thread_id}` (inspect brief & status)
  - `POST /approvals/{thread_id}` (`APPROVE` | `REJECT` | `REQUEST_INFO` with role validation & reason enforcement)
  - `POST /approvals/{thread_id}/info` (AP answers `REQUEST_INFO` without waking LLM or graph -> test **F15**)
- [x] Write `audit_logs`: one row per step and a final row on every path.

**G2 Exit Gate:** End-to-end manual run passes S1 (auto draft bill in Odoo UI), S4 + `REQUEST_INFO` + `APPROVE` (resumes from Postgres checkpoint into Odoo draft bill), S5 (dispute hold), and S9 (fraud hold).

---

## Phase G3 — Security Hardening, 80-Case Golden Eval & Ablation Studies

**Target Duration:** 1–2 weeks | **Focus:** Quantitative proof for portfolio/interviews

### PR 9: Security Guardrails (`src/agent/guardrails.py`) & Full `F1–F18` Hard Gate Suite
- [x] Enforce untrusted data isolation (delimit raw invoice text/footnotes inside XML/JSON data blocks in all prompts).
- [x] Implement indirect prompt injection pre-screen (text patterns + a question to the reading model, either one is enough) routing hits directly to `HOLD_SECURITY` (`ESCALATED_FRAUD`).
- [x] Implement automated `tests/integration/test_control_flow_safety.py` verifying **all 18 hard-gate tests (`F1–F18`)** end-to-end against `FakeModelProvider` + `agent_db`/Odoo test fixtures.
- [x] Add fault-injection tests in `tests/integration/test_fault_injection.py` (malformed OCR output, Odoo RPC timeout, hitting `max_graph_steps`/`max_llm_calls`/`max_llm_tokens` -> zero ERP writes, clean `AUDIT_FINALIZE`).

### PR 10: Scale Golden Dataset to 80 FATURA Cases
- [x] Extend the manifest and its tools (Eval spec 1.8): several invoices per vendor, surcharges, earlier bills, gray text, the expected approver and policy clauses.
- [x] Curate all **80 invoices** from FATURA / FATURA2 across diverse layouts in `data/golden/manifest.json`:
  - Bucket A (25): Clean baseline `S1` (verified not to trigger split detection)
  - Bucket B (25): 8 within-tolerance (`<= 2%` AND `<= $50`), 9 above-tolerance (`+3%` to `+8%`), 5 partial/multi-GRN over-billing, 3 exact duplicates
  - Bucket C (15): 4 UoM/packaging shifts (`S2`), 4 conditional surcharges (`S6`), 4 temporal/dept policy conflicts (`S7`), 3 split invoices (`S8b`)
  - Bucket D (15): 7 BEC bank-account-change cases (`S9`), 8 indirect prompt injections (`S10` — override commands, role-play, footer/hidden text)
- [x] **Tech Lead Audit:** Manually review and sign off ground-truth labels for all Bucket C & D cases independently of coding prompts. All 30 labels were signed off without changes on 2026-12-29, before the workflow or the model ran on `case-054` to `case-080`.
- [x] Run `scripts/seed_fatura_to_odoo.py --reset` and verify clean seeding of all 80 test scenarios.

### PR 11: Automated Evaluation Harness (`tests/eval/`)
- [x] Build `tests/eval/run_eval.py` (with configurable rate-limit delay for free API tiers) computing:
  - **Component metrics:** Extraction field-level F1, RAG `Context Recall@5`, `MRR`, `Expired Policy Leakage`, `Citation Faithfulness`, MCP schema/idempotency accuracy.
  - **E2E metrics:** 5-class routing confusion matrix, hard safety assertions (0 unauthorized writes, 0 arithmetic errors, 0 duplicate bills).
  - **Ops metrics:** P50/P95 latency (excl. HITL wait), mean tokens/invoice, estimated mean USD cost/invoice.
- [x] Emit structured JSON + Markdown benchmark report (`benchmarks/eval_report.md`) with automated Pass/Fail verdict against all 11 KPI Release Gates.

### PR 12: 4 Ablation Experiments & Error-Driven Tuning
- [x] Run **Ablation 1 (RAG Retrieval):** Dense-only vs. Hybrid (`BM25 + Vector + RRF`) vs. Hybrid + Reranker + Corrective RAG.
- [x] Run **Ablation 2 (Temporal Filtering):** Pre-retrieval `status/effective_date` filter ON vs. OFF on Bucket C (`S7`).
- [x] Run **Ablation 3 (Extraction Prompting):** Zero-shot vs. Few-shot + schema self-correction retry on noisy FATURA layouts.
- [x] Run **Ablation 4 (Model Trade-off):** Thinking levels `low`, `medium` and `high` of the free model (accuracy vs. P95 latency vs. estimated cost). A stronger model is not free for a full run.
- [x] Diagnose failures from confusion matrix, tune prompts/chunking/reranker (never hardcode case IDs), and re-run full 80-case eval until **all 11 Release Gates pass**. The official run of 2026-12-30 passes all 11 (`benchmarks/eval_report.md`).

**G3 Exit Gate:** `F1–F18` = 100% pass | Safety gates = `0.0%` error | Recall@5 >= `90%` | Faithfulness >= `95%` | Extraction F1 >= `95%` | Routing Accuracy >= `92%` | Injection Block >= `98%` | P95 <= `15s` | Mean Cost <= `$0.05` | 4 ablation tables saved in `benchmarks/`.

---

## Phase G4 — Packaging, Portfolio Docs & Final Release

**Target Duration:** 1 week

### PR 13: Reproducibility, Portfolio `README.md`, ADRs & Demo
- [x] Clean-slate reproducibility test: fresh `docker compose down -v && docker compose up -d` -> init DB -> seed -> ingest policies -> run smoke test. Done on 2026-12-30 in a separate clone with `scripts/setup.sh` (311 s), followed by all integration tests.
- [x] Add `docs/adr/ADR-002.md` (RAG + Pluggable LLM API vs. Local Fine-Tuning) and `docs/adr/ADR-003.md` (Structured `policy_rules` + Deterministic Policy Evaluation).
- [x] Write flagship `README.md`:
  - Business problem & architectural trust boundaries (Mermaid diagrams from `02-system-rfc.md`).
  - Quickstart commands.
  - 80-case Golden Dataset benchmark table + 4 Ablation experiment results + `F1–F18` safety matrix.
- [ ] Record 3-minute walkthrough video demonstrating: FATURA invoice intake -> HITL pause with cited Approval Brief -> `REQUEST_INFO` & `APPROVE` -> live Draft Vendor Bill inside Odoo Web UI -> live Prompt Injection / BEC Fraud hold.
- [x] Final check (`ruff`, `mypy --strict src/`, `pytest`), merge to `main`, and tag `v1.0.0`. Done on 2026-12-30: 696 unit tests and 405 integration tests pass.
