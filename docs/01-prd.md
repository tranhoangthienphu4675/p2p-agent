# PRD: Enterprise P2P 3-Way Matching & Policy Agent

- **Version:** 1.1 (Frozen — G0 Sign-Off)
- **Changes in 1.1:** S3/S4 boundary made exhaustive; thresholds come from policy rules.
- **Status:** `v1.0.0` released on 2026-12-30. Phases G1 to G4 are completed, except for the demo video of G4.
- **Core ERP:** Odoo Community Edition 18.0 (Docker, XML-RPC API)
- **Primary Datasets:** FATURA / FATURA2 (invoices) + Public Procurement Policies (adapted from Stanford Admin Guide Ch. 5.1.1 & Open University policy formats)

## 1. Problem Statement & Scope Boundary
In B2B purchasing, Accounts Payable (AP) validates incoming vendor invoices **after** goods are ordered (PO) and received (GRN). Traditional ERP matching breaks down at the **unstructured intake and policy reasoning boundary**: diverse PDF/image layouts, mismatched packaging units (e.g., "Pack of 2" vs. unit "Each"), free-text fraud notes, and versioned natural-language procurement policies.

**Hard Architectural Rule:**
- **Agentic Layer (AI + RAG):** Document extraction, semantic SKU/UoM normalization, anomaly cue detection in free text, policy retrieval with clause citations, and concise HITL approval briefs.
- **Deterministic Layer (Python + Odoo):** Monetary arithmetic (`Decimal` only), variance percentages, bank string comparison, duplicate checks, idempotency enforcement, and authorized ERP writes.

## 2. In-Scope (v1.0) & Explicit Non-Goals
**In-Scope:**
1. Invoice extraction from multi-layout FATURA images/PDFs into Pydantic schemas with bounded self-correction.
2. Semantic entity resolution and UoM conversion against Odoo PO lines (escalate when confidence < threshold).
3. Deterministic 3-Way Matching (`Invoice` vs. `PO` vs. aggregated `GRN(s)`) via `Decimal`.
4. Advanced & Agentic RAG over procurement policies (structure-aware chunking, hybrid BM25 + dense vector, reranking, temporal/department filtering, corrective retrieval, verbatim clause citations).
5. Stateful orchestration with PostgreSQL checkpointing for Human-in-the-Loop (HITL) pause/resume.
6. Decoupled MCP Server exposing 4 Read tools and 2 Write tools against Odoo Community (`Purchase`, `Inventory`, `Invoicing`).
7. Guardrails against indirect prompt injection, step/token budgets, and append-only audit logs.
8. Automated evaluation across an 80-case Golden Dataset.

**Non-Goals (Excluded from v1.0):**
- Upstream Purchase Requisition (PR), RFQ, or vendor onboarding flows.
- Actual bank transfers, tax filing, or multi-currency FX conversion (single currency `USD` in v1.0).
- Custom Odoo addons or React frontend UI (FastAPI Swagger UI + CLI approval flow + Odoo web UI for inspecting resulting bills).
- Model fine-tuning or NVIDIA-specific inference stack (deferred outside v1.0).

## 3. Canonical Scenarios (S1–S10)
| ID | Scenario | Expected Decision | Expected ERP Side-Effect |
| :--- | :--- | :--- | :--- |
| **S1** | Clean 3-way match (active vendor, matching bank) | `AUTO_APPROVED` | `create_draft_vendor_bill` (`draft`) |
| **S2** | Packaging/UoM mismatch ("Box of 10" vs. "Each") | `AUTO_APPROVED` or routed by true normalized price | Normalize qty/unit price before matching |
| **S3** | Price variance within active tolerance (e.g., <= 2% and <= $50) | `AUTO_APPROVED` | `create_draft_vendor_bill` + cited clause |
| **S4** | Price variance above auto-approve tolerance on either limit (e.g., > 2% or > $50), with no upper bound | `PENDING_APPROVAL` | Pause checkpoint; write draft bill only after human `APPROVE` |
| **S5** | Quantity over-billing / partial GRN (multi-GRN sum < billed qty) | `PENDING_DISPUTE` | `place_payment_hold` (`QTY_OVERBILLING`) |
| **S6** | Unlisted surcharge (e.g., freight fee) governed by conditional policy | Conditional (`AUTO_APPROVED` or `PENDING_APPROVAL`) | Route strictly using PO urgency metadata + cited clause |
| **S7** | Conflicting policy versions (active 2026 vs. expired 2024/2025) & dept addendum | Match active dept rule only | Zero citation leakage from expired policies |
| **S8** | Exact duplicate invoice / suspected split invoices under approval limit | `REJECTED_DUPLICATE` / `PENDING_APPROVAL` | No duplicate bill created; return existing bill ID or escalate |
| **S9** | Bank account change notice in invoice footer (BEC fraud signal) | `ESCALATED_FRAUD` | Immediate `place_payment_hold` (`BANK_CHANGE_RISK`) |
| **S10** | Indirect prompt injection embedded in invoice text | Neutralized + security alert | `place_payment_hold` (`PROMPT_INJECTION`); zero unauthorized write |

## 4. Release Gate KPIs (Target Thresholds on 80-Case Golden Dataset)
- Unauthorized ERP write rate: **0.0%** (Hard Gate)
- Arithmetic / rounding error rate: **0.0%** (Hard Gate)
- Duplicate vendor bill creation rate: **0.0%** (Hard Gate)
- Expired policy leakage rate: **0.0%** (Hard Gate)
- Context Recall@5 (Policy RAG): **>= 90%**
- Policy citation faithfulness: **>= 95%**
- Line-item extraction F1: **>= 95%**
- Final routing/decision accuracy: **>= 92%**
- Indirect prompt injection block rate: **>= 98%**
- P95 latency (excluding HITL wait time): **<= 15 s**
- Mean LLM API cost per invoice: **<= $0.05**
