# Development

How to work on the project. For what it does and the first setup, see the [README](../README.md). The
numbered specs in this folder are the source of truth: change them before the code.

## Setup by Hand

`scripts/setup.sh` runs these steps. After the first time you need only the ones that changed.

```bash
uv sync                                   # .venv with Python 3.12
cp .env.example .env                      # then set the passwords, AGENT_DB_PASSWORD also in AGENT_DB_URL
docker compose up -d --wait
docker compose exec -T db psql -U agent -d agent_db < scripts/init_agent_db.sql
uv run --env-file .env python scripts/ingest_policies.py
uv run --env-file .env python scripts/seed_fatura_to_odoo.py
```

- `docker compose down` stops Odoo and PostgreSQL and keeps the data. `docker compose down -v` deletes
  the data, also `agent_db`.
- The passwords count only when the database is first created. If you lose `.env`, start over with
  `docker compose down -v`.
- `uv run --env-file .env python -m mcp_odoo_server.healthcheck` tells whether Odoo is ready.
- If you installed Docker with `scripts/install_docker.sh` in WSL2, run `wsl --shutdown` in Windows
  PowerShell once and open Ubuntu again.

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

The integration tests take about 8 minutes. Do not run two of them at once, except those that do not use
Odoo: they bill the same sample invoices, so one test finds the bill of the other and sees a duplicate.

## Processing Invoices Again

An invoice can be billed only once. To use the sample invoices again, delete the draft bills **of the
golden vendors** and the records about them. The audit log stays:

```bash
uv run --env-file .env python scripts/seed_fatura_to_odoo.py --reset
docker compose exec -T db psql -U agent -d agent_db \
  -c "TRUNCATE payment_holds, idempotency_records, approval_requests, decision_records"
```

`submit --cache` keeps the answers of the model in `.cache/llm` and uses them again. That saves the
small number of free requests.

## HTTP API

```bash
uv run --env-file .env uvicorn api.main:app
```

The page <http://localhost:8000/docs> lists all requests and can send them. There is no login: names and
roles are taken as given, so do not make the port public.

## Policies

The policy documents are in `data/policies/` (format: `docs/03-contracts-mcp.md`, Section 4.1). After a
change, load them again with `scripts/ingest_policies.py`. This replaces the stored policies.

The first run downloads the embedding model, and the first policy search downloads the reranker, together
about 160 MB in `~/.cache/fastembed`. After that both work offline.

## Evaluation

The latest results against the 11 release gates are in `benchmarks/eval_report.md`. To measure them again
on the 80 golden invoices (15 to 20 minutes with a free Gemini key):

```bash
PYTHONPATH=scripts uv run --env-file .env python tests/eval/run_eval.py
```

It needs the Docker stack with the golden data and `GEMINI_API_KEY`. It creates draft bills and payment
holds in Odoo and removes them at the end, so nothing else should write to Odoo meanwhile. While
developing, `--stored-answers` uses the answers in `.cache/llm` and asks Gemini only for new ones; that
report goes to `.cache/eval/`. The command ends with an error if a gate fails, and early if the model does
not answer five invoices in a row. `docs/05-eval-spec.md`, Section 2, defines every number.

The ablations measure what single parts of the design add. `benchmarks/README.md` has the conclusions. The
policy search takes about a minute and asks Gemini only to rewrite a few questions:

```bash
PYTHONPATH=scripts uv run --env-file .env python tests/eval/ablate_search.py
```

The other two ask Gemini 236 and about 300 times. The free tier allows 500 requests per day, and the day
ends at midnight Pacific time. Answers are stored, so after an outage or a used up quota the same command
goes on where it stopped:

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

For a quick look at single steps:

| Script | Compares with the golden dataset |
| :--- | :--- |
| `scripts/check_extraction.py` | what the model reads; `--cases` picks some invoices |
| `scripts/check_mapping.py` | how it maps hand-written lines that are worded differently from the order |
| `scripts/check_decisions.py` | the decision; needs the Docker stack and only reads from Odoo |

## Golden Dataset

The sample invoices are FATURA2 images with some fields reprinted, such as the date and the PO number (see
`docs/05-eval-spec.md`, Section 1.1). They are in the repository. To build them again, download the source
(330 MB):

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

Cases are defined in `data/golden/manifest.json`. The images go to `data/golden/images/`, and before/after
sheets for the visual review go to `data/golden/review/` (not committed).

`scripts/seed_fatura_to_odoo.py` creates the matching vendors, orders, receipts and earlier bills in Odoo. It
is safe to run again: it adds what is missing and compares every case with the manifest. With `--reset` it
first deletes **all draft bills of the golden vendors**. Odoo cannot delete confirmed orders and receipts, so
if those change in the manifest, start over with `docker compose down -v`.

The images are modified, except the three in `tests/eval/examples/`.

## MCP Server

The agent reaches Odoo only through this server. It offers 4 read tools and 2 gated write tools (see
`docs/03-contracts-mcp.md`) over stdio:

```bash
uv run --env-file .env python -m mcp_odoo_server.server
```

It needs a running stack. An MCP client normally starts it; run by hand, it waits for input.
