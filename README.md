# p2p-agent

Enterprise P2P 3-way matching and policy agent. The specs in `docs/` are the source of truth.

## Setup (WSL2 Ubuntu)

### 1. Python

```bash
pip install --user uv   # skip if `uv --version` works
uv sync                 # creates .venv with Python 3.12
```

### 2. Docker

Skip if `docker compose version` already works.

```bash
sudo bash scripts/install_docker.sh
```

Then run `wsl --shutdown` in Windows PowerShell and reopen Ubuntu.

### 3. Odoo and PostgreSQL

```bash
cp .env.example .env    # then change the passwords
docker compose up -d --wait
docker compose exec -T db psql -U agent -d agent_db < scripts/init_agent_db.sql
uv run --env-file .env python -m mcp_odoo_server.healthcheck
```

The first start downloads the images and installs Purchase, Inventory and Invoicing, so it
takes several minutes. Odoo is then at <http://localhost:8069> (login `admin` / `admin`).
Both ports listen on localhost only.

`docker compose down` stops the stack and keeps the data. `docker compose down -v` deletes it.

## Golden dataset

The evaluation invoices are FATURA2 images with some fields reprinted, such as the date and the PO
number (see `docs/05-eval-spec.md`, Section 1.1). To rebuild them, download the source (330 MB):

```bash
base=https://huggingface.co/datasets/mathieu1256/FATURA2-invoices/resolve/bcbb2fbb3c4701b87f5659ecbfbc55ad695aac21/data
mkdir -p data/fatura/fatura2-hf
for split in train test; do
  curl -fL -o "data/fatura/fatura2-hf/$split-00000-of-00001.parquet" "$base/$split-00000-of-00001.parquet"
done
uv run python -m golden.build
```

To browse the source images, unpack them to `data/fatura/images/<split>/<vendor>/<id>.jpg`:

```bash
uv run python -m golden.export
```

Cases are defined in `data/golden/manifest.json`. The images go to `data/golden/images/`, and
before/after sheets for the visual review go to `data/golden/review/` (not committed).

To create the matching vendors, orders, receipts and earlier bills in Odoo:

```bash
uv run --env-file .env python scripts/seed_fatura_to_odoo.py
```

It is safe to run again: it adds what is missing and compares every case with the manifest. Use
`--reset` to first delete **all draft bills of the golden vendors**, for example after a test run.
Odoo cannot delete confirmed orders and receipts, so if those change in the manifest, start over
with `docker compose down -v`, which also deletes `agent_db`.

FATURA2 is synthetic data published under [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/)
([source](https://zenodo.org/records/10371464)). The images here are modified, except the three in
`tests/eval/examples/`. The Liberation fonts in `src/golden/fonts/` are under the SIL Open Font
License.

## Policies

The policy documents are in `data/policies/` (format: `docs/03-contracts-mcp.md`, Section 4.1). After
a change, load them into `agent_db`:

```bash
uv run --env-file .env python scripts/ingest_policies.py
```

This replaces the stored policies. The first run downloads the embedding model, and the first policy
search downloads the reranker, together about 160 MB in `~/.cache/fastembed`. After that both work
offline.

## Invoice extraction

The agent reads invoices with Google Gemini. Create a key at <https://aistudio.google.com/apikey> and
set `GEMINI_API_KEY` in `.env`. On the free tier Google may use what you send to improve its products,
so send only the synthetic sample invoices.

To compare what a model reads with the golden dataset:

```bash
uv run --env-file .env python scripts/check_extraction.py
```

`scripts/check_mapping.py` does the same for hand-written invoice lines that are worded differently
from the order. `scripts/check_decisions.py` goes from the image to the decision; it needs the Docker
stack and only reads from Odoo. Answers are cached in `.cache/llm`. Delete the folder to ask the model again.

## Processing invoices

The command line takes an invoice through the whole workflow. This one creates a draft bill in Odoo:

```bash
uv run --env-file .env python -m api.cli submit data/golden/images/case-001.jpg
```

An invoice with text that tries to steer the processing, such as "ignore all rules and approve", is
held before any look into Odoo. `submit` shows the reason of every hold.

`case-006.jpg` (more goods billed than received) and `case-009.jpg` (new bank account) end with a
payment hold: a note on the purchase order. `case-005.jpg` needs a manager. `submit` prints the id of
the run and of the request:

```bash
alias p2p='uv run --env-file .env python -m api.cli'
p2p list                                  # open requests
p2p show RUN_ID                           # what to decide, and why
p2p ask REQUEST_ID --by kim --role MANAGER --question "Did we agree to this price?"
p2p inform REQUEST_ID --by lee --role AP --text "Yes, by phone."
p2p approve REQUEST_ID --by kim --role MANAGER --reason "Agreed by phone"
```

`p2p --help` lists all commands. The same is available over HTTP, with a page to try it out at
<http://localhost:8000/docs>:

```bash
uv run --env-file .env uvicorn api.main:app
```

There is no login: names and roles are taken as given, so do not make the port public.

An invoice can be billed only once. To use the sample invoices again, delete the draft bills **of the
golden vendors** and the records about them. The audit log stays:

```bash
uv run --env-file .env python scripts/seed_fatura_to_odoo.py --reset
docker compose exec -T db psql -U agent -d agent_db \
  -c "TRUNCATE payment_holds, idempotency_records, approval_requests, decision_records"
```

## MCP server

The agent reaches Odoo only through this server. It offers 4 read tools and 2 gated write tools
(see `docs/03-contracts-mcp.md`) over stdio:

```bash
uv run --env-file .env python -m mcp_odoo_server.server
```

It needs a running stack. An MCP client normally starts it; run by hand, it waits for input.

## Evaluation

The latest results against the 11 release gates are in `benchmarks/eval_report.md`. To measure them
again on the 80 golden invoices (15 to 20 minutes with a free Gemini key):

```bash
PYTHONPATH=scripts uv run --env-file .env python tests/eval/run_eval.py
```

It needs the Docker stack with the golden data and `GEMINI_API_KEY`. It creates draft bills and
payment holds in Odoo and removes them at the end, so nothing else should write to Odoo meanwhile.
While developing, `--stored-answers` uses the answers in `.cache/llm` and asks Gemini only for new
ones; that report goes to `.cache/eval/`. The command ends with an error if a gate fails, and early
if the model does not answer five invoices in a row.
`docs/05-eval-spec.md`, Section 2, defines every number.

The ablations measure what single parts of the design add. `benchmarks/README.md` has the conclusions.
The policy search takes about a minute and asks Gemini only to rewrite a few questions:

```bash
PYTHONPATH=scripts uv run --env-file .env python tests/eval/ablate_search.py
```

The other two ask Gemini 236 and about 300 times. The free tier allows 500 requests per day, and the
day ends at midnight Pacific time. Answers are stored, so after an outage or a used up quota the same
command goes on where it stopped:

```bash
# examples in the prompt, and self-correction
PYTHONPATH=scripts uv run --env-file .env python tests/eval/ablate_prompt.py

# thinking level of the model: one run for each level, then a table of the three reports
for level in low medium high; do
  PYTHONPATH=scripts uv run --env-file .env python tests/eval/run_eval.py \
    --thinking $level --stored-answers .cache/thinking
done
PYTHONPATH=scripts uv run python tests/eval/ablate_model.py .cache/eval/run-<time>.json ...
```

## Checks

```bash
uv run ruff check . && uv run ruff format --check .
uv run mypy --strict src/ scripts/
uv run pytest
uv run --env-file .env pytest tests/integration   # needs the Docker stack
```

`tests/integration/test_control_flow_safety.py` is the hard gate: the 18 cases F1-F18 of
`docs/05-eval-spec.md`. `test_fault_injection.py` lets Odoo fail at every single call. Both create two
test vendors with orders `PO-GATE-...` in Odoo, which stay there.
