"""Needs the running Docker stack: uv run --env-file .env pytest tests/integration"""

import os

import psycopg
import pytest

from mcp_odoo_server.healthcheck import missing_modules


def test_odoo_has_required_modules() -> None:
    assert (
        missing_modules(
            os.environ["ODOO_URL"],
            os.environ["ODOO_DB"],
            os.environ["ODOO_USER"],
            os.environ["ODOO_PASSWORD"],
        )
        == []
    )


def test_agent_db_has_pgvector() -> None:
    with psycopg.connect(os.environ["AGENT_DB_URL"]) as conn:
        row = conn.execute("SELECT 1 FROM pg_extension WHERE extname = 'vector'").fetchone()
    assert row is not None


def test_agent_role_cannot_connect_to_odoo_db() -> None:
    url = psycopg.conninfo.make_conninfo(os.environ["AGENT_DB_URL"], dbname=os.environ["ODOO_DB"])
    with pytest.raises(psycopg.OperationalError, match="permission denied"):
        psycopg.connect(url)
