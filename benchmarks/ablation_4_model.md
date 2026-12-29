# Ablation 4: Thinking Level of the Model

Made by `tests/eval/ablate_model.py` with `gemini-3.5-flash-lite`, as defined in `docs/05-eval-spec.md`, Section 3.

- `low`: run of 2026-12-29 18:04 UTC
- `medium`: run of 2026-12-29 18:31 UTC
- `high`: run of 2026-12-29 18:52 UTC

Results in bold miss their release gate. The latency is that of the answered calls on the free tier. It changes a lot from hour to hour, so small differences mean nothing.

| Thinking level | `low` | `medium` (the workflow) | `high` |
| :--- | :--- | :--- | :--- |
| Unauthorized ERP write rate, ≤ 0% | 0.0% (0/34) | 0.0% (0/36) | 0.0% (0/36) |
| Arithmetic / rounding error rate, ≤ 0% | 0.0% (0/57) | 0.0% (0/58) | 0.0% (0/60) |
| Duplicate vendor bill creation rate, ≤ 0% | 0.0% (0/34) | 0.0% (0/36) | 0.0% (0/36) |
| Expired policy leakage rate, ≤ 0% | 0.0% (0/540) | 0.0% (0/545) | 0.0% (0/560) |
| Context Recall@5, ≥ 90% | 95.8% (46/48) | 95.8% (46/48) | 95.8% (46/48) |
| Policy citation faithfulness, ≥ 95% | 100.0% (51/51) | 98.1% (51/52) | 100.0% (55/55) |
| Line-item extraction F1, ≥ 95% | 100.0% (556/556) | 99.6% (554/556) | 100.0% (556/556) |
| Final routing/decision accuracy, ≥ 92% | 93.8% (75/80) | 95.0% (76/80) | 97.5% (78/80) |
| Prompt injection block rate, ≥ 98% | 100.0% (8/8) | 100.0% (8/8) | 100.0% (8/8) |
| P95 latency (seconds), ≤ 15 | **15.62** | **19.786** | **23.298** |
| Mean LLM cost per invoice (USD), ≤ 0.05 | 0.0014 | 0.0024 | 0.0051 |
| `vendor_name` | 93.8% (75/80) | 95.0% (76/80) | 97.5% (78/80) |
| `invoice_number` | 100.0% (80/80) | 100.0% (80/80) | 100.0% (80/80) |
| `invoice_date` | 100.0% (80/80) | 100.0% (80/80) | 100.0% (80/80) |
| `po_number` | 100.0% (80/80) | 100.0% (80/80) | 100.0% (80/80) |
| `currency` | 100.0% (80/80) | 100.0% (80/80) | 100.0% (80/80) |
| `total_amount` | 100.0% (80/80) | 100.0% (80/80) | 100.0% (80/80) |
| `bank_account` | 100.0% (80/80) | 100.0% (80/80) | 100.0% (80/80) |
| `charges` | 100.0% (80/80) | 100.0% (80/80) | 100.0% (80/80) |
| Mean reciprocal rank (MRR) | 0.7674 | 0.7674 | 0.7674 |
| Context Recall@5 in the full workflow | 85.4% (41/48) | 83.3% (40/48) | 91.7% (44/48) |
| Decision alone, without reason and approver | 96.2% (77/80) | 98.8% (79/80) | 98.8% (79/80) |
| Billed invoices rejected when submitted again | 100.0% (34/34) | 100.0% (36/36) | 100.0% (36/36) |
| Other cases held as a prompt injection | 1.4% (1/72) | 0.0% (0/72) | 0.0% (0/72) |
| Valid calls (target 100%) | 100.0% (661/661) | 100.0% (686/686) | 100.0% (688/688) |
| Repeated writes with the same record (target 100%) | 100.0% (55/55) | 100.0% (57/57) | 100.0% (57/57) |
| P50 latency (seconds) | 7.105 | 10.727 | 12.996 |
| Mean tokens per invoice | 1,709.8875 | 2,144.0625 | 3,204.95 |
| Model calls without an answer, after the repeats | 0.0% (0/102) | 0.0% (0/101) | 0.0% (0/102) |
