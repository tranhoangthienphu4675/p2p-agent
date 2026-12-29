# Benchmarks

How the system performs on the 80 golden invoices, and which parts of the design are worth keeping.
`docs/05-eval-spec.md` defines every number, in Section 2 for the release gates and in Section 3 for
the ablations.

| File | Content |
| :--- | :--- |
| `eval_report.md`, `eval_report.json` | Latest official run against the 11 release gates, with every mistake |
| `ablation_1_retrieval.md` | What every part of the policy search adds |
| `ablation_2_date_filter.md` | What the filter for policies in force prevents |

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
