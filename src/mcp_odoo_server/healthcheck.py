"""Check that Odoo answers over XML-RPC and has the required apps installed.

Run with: uv run --env-file .env python -m mcp_odoo_server.healthcheck
"""

import os
import sys

from mcp_odoo_server.odoo_client import OdooClient

REQUIRED_MODULES = ("account", "purchase", "stock")


def missing_modules(url: str, db: str, user: str, password: str) -> list[str]:
    """Return the required Odoo modules that are not installed."""
    rows = OdooClient(url, db, user, password).search_read(
        "ir.module.module",
        [["name", "in", list(REQUIRED_MODULES)], ["state", "=", "installed"]],
        ["name"],
    )
    installed = {row["name"] for row in rows}
    return [name for name in REQUIRED_MODULES if name not in installed]


def main() -> int:
    missing = missing_modules(
        url=os.environ["ODOO_URL"],
        db=os.environ["ODOO_DB"],
        user=os.environ["ODOO_USER"],
        password=os.environ["ODOO_PASSWORD"],
    )
    if missing:
        print(f"Odoo is reachable but these modules are not installed: {', '.join(missing)}")
        return 1
    print(f"Odoo is ready: {', '.join(REQUIRED_MODULES)} installed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
