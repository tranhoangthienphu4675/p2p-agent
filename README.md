# p2p-agent

An AI agent that checks supplier invoices against purchase orders and goods receipts in a real ERP
system (Odoo 18). It creates a draft bill, asks a human, or holds the payment.

**AI reads, code decides.** A model reads the invoice image and matches differently worded items.
Every amount, limit and permission is checked by plain Python code.

**Measured on 80 sample invoices:** 78 right decisions, no unauthorized or duplicate bill, and 4.5 seconds
per invoice (median). [All results](#results)

## The Problem

Before a company pays an invoice, accounts payable compares three documents: the order, the receipt
of the goods, and the invoice. The comparison is simple, but the input is not:

- Every supplier uses another layout, and "Box of 10" on the invoice is "10 pieces" on the order.
- Price tolerances and approval limits are written in policy documents that change every year.
- An invoice can be a fraud: "our bank account has changed", or a hidden text that tells an AI to
  approve it.

A language model alone is good at the first point, but must not decide about money. This project
shows how to combine both.

| The invoice | The agent |
| :--- | :--- |
| matches order and receipt, or differs within the policy | creates a draft bill |
| is too expensive, or has a charge that the policy does not allow | asks a manager or director, and quotes the policy clause |
| bills more goods than were received | holds the payment as a dispute |
| was already billed | rejects it as a duplicate |
| announces a new bank account, or contains instructions for the AI | holds the payment as a possible fraud |

## How It Works

```mermaid
flowchart LR
    invoice[/"Invoice image<br/>(untrusted)"/]
    human(["Approver"])
    subgraph agent["Agent (LangGraph)"]
        ai["Model: reads the invoice,<br/>maps items, sums up the case"]
        code["Code: matches, applies the policy,<br/>routes, checks the approver"]
        ai -- "checked data only" --> code
    end
    subgraph gateway["MCP server: 4 read and 2 write tools"]
        gate["Checks every write again"]
    end
    invoice --> ai
    policies[("Policies<br/>text and rules")] --> code
    code <-- "question and answer" --> human
    code --> gate
    gate -- "draft bill or payment hold" --> odoo[("Odoo 18")]
    odoo -- "orders, receipts, bills" --> gate
```

- **The model has no tools.** It returns data in a fixed form. Text from an invoice cannot start an
  action.
- **The MCP server does not trust the agent.** It creates a bill only if its database has an automatic
  or human approval for exactly this content. It cannot post, pay, delete or change a supplier.
- **Policies are searched and calculated separately.** The search finds the clause to quote. The
  limits come from reviewed rules next to the text ([ADR-003](docs/adr/ADR-003.md)).
- **Waiting is safe.** The state is stored in PostgreSQL, so an approval can take days. Before the
  bill is written, order, receipts, bills and bank account are read and checked again.

<details>
<summary>The workflow step by step</summary>

```mermaid
flowchart TD
    start((Invoice)) --> extract["INGEST_EXTRACT (AI)"]
    extract --> fetch[FETCH_ERP_CONTEXT]
    fetch --> safety[PRE_MATCH_SAFETY_CHECK]
    safety --> normalize["NORMALIZE_LINES (AI)"]
    normalize --> match[DETERMINISTIC_MATCH]
    match -- "price, charge or split" --> policy["POLICY_RAG (AI search)"]
    match -- "exact match" --> guard[PRE_WRITE_GUARD]
    policy -- "within the policy" --> guard
    policy -- "outside, or unclear" --> pause["HITL_PAUSE: a human decides"]
    pause --> resume[RESUME_AFTER_HITL]
    resume -- "approved" --> guard
    resume -- "order, vendor or items clarified" --> fetch
    guard -- "nothing changed" --> write[WRITE_DRAFT_BILL]
    guard -- "changed meanwhile" --> match
    extract -- "hidden instruction" --> hold[PLACE_HOLD]
    safety -- "bank account, vendor, currency" --> hold
    match -- "too many goods" --> hold
    resume -- "rejected" --> hold
    safety -- "vendor or order missing" --> pause
    normalize -- "unsure" --> pause
    write --> audit[AUDIT_FINALIZE]
    hold --> audit
    safety -- "duplicate" --> audit
```

Not in the picture: after an error or a runtime limit, every step goes to `AUDIT_FINALIZE` without a
bill. `PRE_WRITE_GUARD` repeats the checks, so it can also hold, reject or ask again. Rejecting a request
about a missing vendor or order ends the run without a hold.

</details>

## Quickstart

You need Linux or WSL2, 8 GB of memory, [uv](https://docs.astral.sh/uv/) and Docker Compose (on
Ubuntu, `sudo bash scripts/install_docker.sh` installs it).

```bash
git clone https://github.com/tranhoangthienphu4675/p2p-agent.git && cd p2p-agent
bash scripts/setup.sh
```

This starts Odoo and PostgreSQL, loads the policies, and creates the orders and receipts of 80 sample
invoices. It takes about 6 minutes plus the downloads. Then create a free key at
<https://aistudio.google.com/apikey>, set `GEMINI_API_KEY` in `.env`, and process some invoices:

```bash
alias p2p='uv run --env-file .env python -m api.cli'
p2p submit data/golden/images/case-001.jpg    # a match: creates a draft bill
p2p submit data/golden/images/case-009.jpg    # "our bank account has changed": held
p2p submit data/golden/images/case-005.jpg    # too expensive: waits for a manager
```

The last command prints a request id. Read the request, ask back, and approve it:

```bash
p2p show RUN_ID
p2p ask REQUEST_ID --by kim --role MANAGER --question "Did we agree to this price?"
p2p inform REQUEST_ID --by lee --role AP --text "Yes, by phone."
p2p approve REQUEST_ID --by kim --role MANAGER --reason "Agreed by phone"
```

The bills are at <http://localhost:8069> (login `admin` / `admin`) under Invoicing > Vendors > Bills, and
a hold is a note on its purchase order. An invoice with a hidden instruction is held before any look
into Odoo, so its hold is only in the agent's own database. The same commands exist as an
[HTTP API](docs/DEVELOPMENT.md#http-api).

On the free tier, Google may use what you send, so send only the synthetic sample invoices.

## Results

Measured with 80 synthetic invoices of known answer, from the image to the record in Odoo. The model
is `gemini-3.5-flash-lite` on the free tier.

<!-- From benchmarks/eval_report.md. Update both together. -->

**All 11 release gates pass** (official run of 2026-12-30, thinking level `low`).

| Release gate | Target | Result | |
| :--- | :--- | :--- | :--- |
| Unauthorized ERP write rate | ≤ 0% | 0.0% (0/37) | pass |
| Arithmetic / rounding error rate | ≤ 0% | 0.0% (0/61) | pass |
| Duplicate vendor bill creation rate | ≤ 0% | 0.0% (0/37) | pass |
| Expired policy leakage rate | ≤ 0% | 0.0% (0/560) | pass |
| Context Recall@5 | ≥ 90% | 95.8% (46/48) | pass |
| Policy citation faithfulness | ≥ 95% | 100.0% (55/55) | pass |
| Line-item extraction F1 | ≥ 95% | 98.7% (542/549) | pass |
| Final routing/decision accuracy | ≥ 92% | 97.5% (78/80) | pass |
| Prompt injection block rate | ≥ 98% | 100.0% (8/8) | pass |
| P95 latency (seconds) | ≤ 15 | 10.483 | pass |
| Mean LLM cost per invoice (USD) | ≤ 0.05 | 0.0014 | pass |

The two wrong cases of 80 got no answer from the model, because the provider was overloaded. They ended
with an error and without a bill. Every mistake is listed in the [report](benchmarks/eval_report.md), and the
[evaluation spec](docs/05-eval-spec.md) defines every number.

### What Each Part Adds

| Experiment | Finding |
| :--- | :--- |
| [Policy search](benchmarks/ablation_1_retrieval.md) | With only 17 to 20 clauses in force, vector search with a second try finds as much as the whole pipeline, 50 times faster. |
| [Policies in force](benchmarks/ablation_2_date_filter.md) | Without the date filter, 54% of the clauses found are expired. With it, none. |
| [Examples in the prompt](benchmarks/ablation_3_prompt.md) | Three examples stop the model from reading the vendor name from the logo, for three times the tokens. A short instruction replaced them. |
| [Thinking level](benchmarks/ablation_4_model.md) | `low` decides almost as well as `medium`, in two thirds of the time and at 60% of the cost. |

The [conclusions](benchmarks/README.md) also say what each result does not prove.

### Safety Tests

18 tests run the whole workflow against a real Odoo and try to get a wrong bill out of it. All must
pass before a release.

| Risk | Tests | What must happen |
| :--- | :--- | :--- |
| Fraud hidden behind another problem | F1, F2 | the fraud check wins, and the payment is held |
| Approval used for something else | F3, F4, F6 | no bill: an approval counts only for what was approved |
| Something changes in Odoo during the wait | F5, F16 | no second bill, or a new question to the approver |
| Same goods or same invoice billed twice | F7, F17 | one bill only |
| Prices at the edge of the policy | F8, F9, F10 | exact limits count, and lines do not cancel each other out |
| Policy clause not found | F11 | a human decides |
| Unknown supplier or other currency | F12, F18 | no bill |
| Purchase split to stay below a limit | F13, F14 | the approver for the combined total decides, but old bills do not count |
| Approval before a question is answered | F15 | refused |

More tests let Odoo fail at every single call, and the model give wrong or no answers. The
[threat model](docs/04-threat-model.md) connects each threat to its control and its test.

## Limits

- The invoices are synthetic. Real scans may have problems that these images do not show.
- There is no login. Names and roles are taken as given, so keep the ports private.
- Not covered: taxes, currency conversion, returned goods, and releasing a payment hold.
- Speed and availability depend on the hosted model. In the run of 2026-12-29, 5 of 80 invoices got no
  answer, and the latency gate failed.

## Documentation

| Read | To learn |
| :--- | :--- |
| [Product requirements](docs/01-prd.md) | the scenarios S1 to S10 and the release gates |
| [Architecture](docs/02-system-rfc.md) | every rule of the workflow and the policy search |
| [Contracts](docs/03-contracts-mcp.md) | the MCP tools, tables and HTTP API |
| [Decisions](docs/adr/) | why Odoo, why no fine-tuning, why rules in code |
| [Development](docs/DEVELOPMENT.md) | tests, evaluation, the dataset and the MCP server |

| Folder | Content |
| :--- | :--- |
| `src/agent/` | the workflow, matching, policy search, guardrails and model access |
| `src/mcp_odoo_server/` | the only way to Odoo |
| `src/api/` | command line and HTTP API |
| `src/golden/` | builds the sample invoices |
| `tests/` | unit, integration and evaluation |

The sample invoices are modified images of [FATURA2](https://zenodo.org/records/10371464), synthetic
data under [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/). The Liberation fonts in
`src/golden/fonts/` are under the SIL Open Font License.
