# Ablation 2: Filter for Policies in Force

Measured on 2026-12-29 by `tests/eval/ablate_search.py`, as defined in `docs/05-eval-spec.md`, Section 3.

- **Policies:** 36 clauses. 17 to 20 of them are in force for one department.
- **Golden cases:** 29 invoices that need a policy. They lead to only 8 different questions.
- **Free questions:** 60 searches, 20 questions for 3 departments.

## The 4 cases with conflicting policies (S7)

| Search | Expired clauses | Recall@5 | Right clause first | MRR |
| :--- | :--- | :--- | :--- | :--- |
| With the filter (the workflow) | 0.0% (0/40) | 100.0% (7/7) | 57.1% (4/7) | 0.762 |
| Without the filter | 50.0% (20/40) | 100.0% (7/7) | 42.9% (3/7) | 0.600 |

## Golden cases

| Search | Expired clauses | Recall@5 | Right clause first | MRR |
| :--- | :--- | :--- | :--- | :--- |
| With the filter (the workflow) | 0.0% (0/285) | 95.8% (46/48) | 58.3% (28/48) | 0.767 |
| Without the filter | 54.0% (154/285) | 95.8% (46/48) | 18.8% (9/48) | 0.478 |

## Free questions

| Search | Expired clauses | Recall@5 | Right clause first | MRR |
| :--- | :--- | :--- | :--- | :--- |
| With the filter (the workflow) | 0.0% (0/300) | 93.3% (56/60) | 78.3% (47/60) | 0.851 |
| Without the filter | 41.7% (125/300) | 90.0% (54/60) | 46.7% (28/60) | 0.613 |
