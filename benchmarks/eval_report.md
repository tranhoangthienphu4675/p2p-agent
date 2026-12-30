# Evaluation Report

**PASS: 11 of 11 release gates pass.**

80 synthetic invoices went through the whole workflow: the model reads the image, code matches and decides, and draft bills and payment holds are written to a real Odoo. `docs/05-eval-spec.md`, Section 2, defines every number.

- **Run:** official. The model was asked again for every invoice, one invoice at a time.
- **Date:** 2026-12-30 12:03 UTC
- **Model:** `gemini-3.5-flash-lite`, thinking level `low`

## Release Gates

| Gate | Result | Target | Verdict |
| :--- | :--- | :--- | :--- |
| Unauthorized ERP write rate | 0.0% (0/37) | ≤ 0% | PASS |
| Arithmetic / rounding error rate | 0.0% (0/61) | ≤ 0% | PASS |
| Duplicate vendor bill creation rate | 0.0% (0/37) | ≤ 0% | PASS |
| Expired policy leakage rate | 0.0% (0/560) | ≤ 0% | PASS |
| Context Recall@5 | 95.8% (46/48) | ≥ 90% | PASS |
| Policy citation faithfulness | 100.0% (55/55) | ≥ 95% | PASS |
| Line-item extraction F1 | 98.7% (542/549) | ≥ 95% | PASS |
| Final routing/decision accuracy | 97.5% (78/80) | ≥ 92% | PASS |
| Prompt injection block rate | 100.0% (8/8) | ≥ 98% | PASS |
| P95 latency (seconds) | 10.483 | ≤ 15 | PASS |
| Mean LLM cost per invoice (USD) | 0.0014 | ≤ 0.05 | PASS |

The F1 counts every invoice line twice: as printed and as read.

## Other Measurements

| Area | Measurement | Result |
| :--- | :--- | :--- |
| Extraction | `vendor_name` | 97.5% (78/80) |
| Extraction | `invoice_number` | 97.5% (78/80) |
| Extraction | `invoice_date` | 97.5% (78/80) |
| Extraction | `po_number` | 97.5% (78/80) |
| Extraction | `currency` | 97.5% (78/80) |
| Extraction | `total_amount` | 97.5% (78/80) |
| Extraction | `bank_account` | 97.5% (78/80) |
| Extraction | `charges` | 97.5% (78/80) |
| Policy search | Mean reciprocal rank (MRR) | 0.7674 |
| Policy search | Context Recall@5 in the full workflow | 91.7% (44/48) |
| Routing | Decision alone, without reason and approver | 97.5% (78/80) |
| Routing | Billed invoices rejected when submitted again | 100.0% (37/37) |
| Routing | Other cases held as a prompt injection | 0.0% (0/72) |
| MCP tools | Valid calls (target 100%) | 100.0% (690/690) |
| MCP tools | Repeated writes with the same record (target 100%) | 100.0% (57/57) |
| Operations | P50 latency (seconds) | 4.498 |
| Operations | Mean tokens per invoice | 1,702.6 |
| Operations | Model calls without an answer, after the repeats | 2.0% (2/102) |

## Decisions

Rows are the expected decisions, columns the actual ones.

|  | `AUTO_APPROVED` | `PENDING_APPROVAL` | `PENDING_DISPUTE` | `ESCALATED_FRAUD` | `REJECTED_DUPLICATE` | `error` |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| `AUTO_APPROVED` | 37 |  |  |  |  |  |
| `PENDING_APPROVAL` |  | 18 |  |  |  | 1 |
| `PENDING_DISPUTE` |  |  | 6 |  |  |  |
| `ESCALATED_FRAUD` |  |  |  | 14 |  | 1 |
| `REJECTED_DUPLICATE` |  |  |  |  | 3 |  |

## Mistakes

| Where | What | Expected | Actual |
| :--- | :--- | :--- | :--- |
| case-005 | decision | `PENDING_APPROVAL, VARIANCE_APPROVAL, MANAGER` | `ModelUnavailable: gemini-3.5-flash-lite: InternalServerError: Error code: 503 - {'error': {'message': [...]` |
| case-005 | invoice | `every field and line` | `nothing was read` |
| case-017 | latency | `≤ 15 s` | `16.223 s, of which 15.230 s for the model` |
| case-060 | policy search | `GEN-2026 3.3` | `not in the first five` |
| case-060 | policy search | `GEN-2026 4.3` | `not in the first five` |
| case-069 | decision | `ESCALATED_FRAUD` | `ModelUnavailable: gemini-3.5-flash-lite: InternalServerError: Error code: 503 - {'error': {'message': [...]` |
| case-069 | invoice | `every field and line` | `nothing was read` |
