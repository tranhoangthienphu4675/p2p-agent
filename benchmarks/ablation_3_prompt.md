# Ablation 3: Prompt for Reading an Invoice

Measured on 2026-12-29 by `tests/eval/ablate_prompt.py` with `gemini-3.5-flash-lite`, as defined in `docs/05-eval-spec.md`, Section 3.

The time is that of the answered calls on the free tier. It changes a lot from hour to hour, so small differences mean nothing.

## Images as they are (80 invoices)

| Prompt | Invoices without a mistake | Same, a lost last full stop does not count | Line-item F1 | Vendor name | Signs of fraud | Corrections | Mean tokens | Mean cost | Median time |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| No examples, first answer only | 95.0% (76/80) | 95.0% (76/80) | 100.0% (556/556) | 95.0% (76/80) | 98.8% (79/80) | 0 | 2,041 | $0.0025 | 4.2 s |
| No examples, with self-correction (the workflow) | 95.0% (76/80) | 95.0% (76/80) | 100.0% (556/556) | 95.0% (76/80) | 98.8% (79/80) | 0 | 2,041 | $0.0025 | 4.2 s |
| 3 examples, first answer only | 98.8% (79/80) | 98.8% (79/80) | 100.0% (556/556) | 100.0% (80/80) | 98.8% (79/80) | 0 | 6,347 | $0.0043 | 7.7 s |
| 3 examples, with self-correction | 98.8% (79/80) | 98.8% (79/80) | 100.0% (556/556) | 100.0% (80/80) | 98.8% (79/80) | 0 | 6,347 | $0.0043 | 7.7 s |

## Poor scans (38 invoices, two of every layout)

| Prompt | Invoices without a mistake | Same, a lost last full stop does not count | Line-item F1 | Vendor name | Signs of fraud | Corrections | Mean tokens | Mean cost | Median time |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| No examples, first answer only | 55.3% (21/38) | 81.6% (31/38) | 71.9% (184/256) | 92.1% (35/38) | 100.0% (38/38) | 0 | 2,226 | $0.0030 | 8.0 s |
| No examples, with self-correction (the workflow) | 55.3% (21/38) | 81.6% (31/38) | 71.9% (184/256) | 92.1% (35/38) | 100.0% (38/38) | 0 | 2,226 | $0.0030 | 8.0 s |
| 3 examples, first answer only | 71.1% (27/38) | 84.2% (32/38) | 82.0% (210/256) | 100.0% (38/38) | 100.0% (38/38) | 0 | 6,341 | $0.0043 | 8.4 s |
| 3 examples, with self-correction | 71.1% (27/38) | 84.2% (32/38) | 82.0% (210/256) | 100.0% (38/38) | 100.0% (38/38) | 0 | 6,341 | $0.0043 | 8.4 s |
