# Benchmarks

How the system performs on the 80 golden invoices, and which parts of the design are worth keeping.
`docs/05-eval-spec.md` defines every number, in Section 2 for the release gates and in Section 3 for
the ablations.

| File | Content |
| :--- | :--- |
| `eval_report.md`, `eval_report.json` | Latest official run against the 11 release gates, with every mistake |
| `ablation_1_retrieval.md` | What every part of the policy search adds |
| `ablation_2_date_filter.md` | What the filter for policies in force prevents |
| `ablation_3_prompt.md` | What examples in the prompt and self-correction add to the reading of an invoice |
| `ablation_4_model.md` | Accuracy, time and cost at three thinking levels of the model |

The samples are small, so a difference of one or two cases proves nothing.

## Ablation 1: Policy Search
**On the present policies, vector search with the corrective loop finds as much as the whole
workflow, in 9 ms instead of about 460 ms per search.**

- With the corrective loop, both find all 60 free questions. The golden cases differ by one clause.
- Vector search alone needs the second try once, the workflow four times. Each one costs a model call.
- The full text search makes the result worse until the reranker corrects it.
- The reranker puts the right clause first more often for the free questions (47 instead of 41 of
  60), but less often for the golden cases (28 instead of 46 of 48). The workflow only needs the
  clause to be among the first five.
- **Limit of this result:** 17 to 20 clauses are in force for a department, and the search passes 20
  candidates to the reranker. So the reranker always sees every clause, and the full text search
  cannot change its result. With hundreds of clauses this may be different, and it is not tested here.

## Ablation 2: Filter for Policies in Force
**Without the filter, about half of the clauses that the search returns are expired.**

- It is 54% for the golden cases and 42% for the free questions, instead of 0%. This alone would fail
  the hard gate for expired policies.
- The clause in force comes first in only 9 of 48 cases, instead of 28.
- It is still among the first five in all cases with conflicting policies (S7). There are only two
  expired policies so far, and every year adds one that competes for the five places.
- The amounts and limits of a decision do not come from the search. Code reads them from
  `policy_rules` with the same filter, so an expired clause could mislead the reader of an approval
  brief, but not change a limit.

## Ablation 3: Prompt for Reading an Invoice
**Three examples stop the model from taking the vendor name from the logo. Otherwise they add almost
nothing, for three times the tokens.**

- Without examples, 4 of 80 names and 3 of 38 names on poor scans are read from the logo, although
  the right name is printed below it. With examples, all names are right.
- On poor scans, 27 instead of 21 of 38 invoices are read without a mistake. Most of this difference
  is the full stop at the end of a description. If a lost one does not count, it is 32 instead of 31.
- Self-correction was never needed: all 236 first answers had the right form. It stays as a safety
  net, because it costs nothing until an answer is wrong.
- Both prompts miss one of the two signs of fraud in case-072, where the invoice is assigned to
  another company that wants the money. The workflow still stops it, because code compares the bank
  account with the one in Odoo.
- **Used since then:** a short instruction about logos instead of the examples, without their tokens.
  In the official run of 2026-12-30, all 78 invoices that were read have the right vendor name.
- **Limit of this result:** the poor scans are made by a program from clean images. Real scans may
  have other problems.

## Ablation 4: Thinking Level of the Model
**`low` decides almost as well as `medium`, in about two thirds of the time and at 60% of the cost. The
workflow uses it since then.**

- Right decisions are 75, 76 and 78 of 80 for `low`, `medium` and `high`. Every wrong decision has the
  same cause, a vendor name read from the logo. This is the error that Ablation 3 is about.
- The P95 latency is 15.6, 19.8 and 23.3 seconds, and the limit is 15. So no level met it in this
  experiment. Almost all of it is the time of the model.
- Two mistakes changed no decision. `low` held a changed bank account (case-070) with the reason
  "hidden instruction", and `medium` read a unit price of 95.56 as 95.66 (case-065).
- **Limit of this result:** one run for each level, at a busy hour. `medium` had a P95 between 16.5 and
  21.8 seconds in other runs, and `low` had 10.5 seconds in the official run of 2026-12-30. So the
  latency gate can pass on one day and fail on another.
