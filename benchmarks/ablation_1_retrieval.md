# Ablation 1: Policy Search

Measured on 2026-12-29 by `tests/eval/ablate_search.py`, as defined in `docs/05-eval-spec.md`, Section 3.

- **Policies:** 36 clauses. 17 to 20 of them are in force for one department.
- **Golden cases:** 29 invoices that need a policy. They lead to only 8 different questions.
- **Free questions:** 60 searches, 20 questions for 3 departments.
- **Second try:** costs one more model call, which is not part of the median time.

## Golden cases

| Search | Recall@5 | Right clause first | MRR | Second tries | Median time |
| :--- | :--- | :--- | :--- | :--- | :--- |
| Vector only | 97.9% (47/48) | 95.8% (46/48) | 0.963 | 0 | 9 ms |
| Vector + full text (RRF) | 97.9% (47/48) | 58.3% (28/48) | 0.775 | 0 | 9 ms |
| Vector + full text + reranker | 95.8% (46/48) | 58.3% (28/48) | 0.767 | 0 | 459 ms |
| The workflow: all of it + corrective loop | 95.8% (46/48) | 58.3% (28/48) | 0.767 | 0 | 459 ms |
| Vector only + corrective loop | 97.9% (47/48) | 95.8% (46/48) | 0.963 | 0 | 9 ms |

## Free questions

| Search | Recall@5 | Right clause first | MRR | Second tries | Median time |
| :--- | :--- | :--- | :--- | :--- | :--- |
| Vector only | 98.3% (59/60) | 68.3% (41/60) | 0.808 | 0 | 9 ms |
| Vector + full text (RRF) | 85.0% (51/60) | 60.0% (36/60) | 0.701 | 0 | 9 ms |
| Vector + full text + reranker | 93.3% (56/60) | 78.3% (47/60) | 0.851 | 0 | 459 ms |
| The workflow: all of it + corrective loop | 100.0% (60/60) | 80.0% (48/60) | 0.887 | 4 | 459 ms |
| Vector only + corrective loop | 100.0% (60/60) | 68.3% (41/60) | 0.814 | 1 | 9 ms |
