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

## Checks

```bash
uv run ruff check . && uv run ruff format --check .
uv run mypy --strict src/
uv run pytest
uv run --env-file .env pytest tests/integration   # needs the Docker stack
```
