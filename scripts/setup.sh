#!/bin/bash
# Sets up the project for its first use. Safe to run again: passwords and data stay as they are.
# Usage: bash scripts/setup.sh
set -euo pipefail
cd "$(dirname "$0")/.."

if [[ ! -f .env ]]; then
    password() { od -An -N16 -tx1 /dev/urandom | tr -d ' \n'; }
    agent=$(password)
    (
        umask 077
        sed -e "s/^POSTGRES_PASSWORD=.*/POSTGRES_PASSWORD=$(password)/" \
            -e "s/^ODOO_DB_PASSWORD=.*/ODOO_DB_PASSWORD=$(password)/" \
            -e "s/^AGENT_DB_PASSWORD=.*/AGENT_DB_PASSWORD=$agent/" \
            -e "s/agent:change-me@/agent:$agent@/" .env.example > .env
    )
    echo "Created .env with new database passwords."
fi

echo "Starting Odoo and PostgreSQL. The first start takes a few minutes."
uv sync --quiet
docker compose up -d --wait
docker compose exec -T db psql -q -U agent -d agent_db < scripts/init_agent_db.sql

echo "Loading the policies and the golden orders. The first time takes about 5 minutes."
uv run --env-file .env python scripts/ingest_policies.py
uv run --env-file .env python scripts/seed_fatura_to_odoo.py

echo
echo "Ready. Odoo: http://localhost:8069 (login admin / admin)."
if grep -q '^GEMINI_API_KEY=$' .env; then
    echo "Next: set GEMINI_API_KEY in .env. A free key: https://aistudio.google.com/apikey"
fi
