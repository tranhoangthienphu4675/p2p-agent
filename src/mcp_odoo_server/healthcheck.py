"""Check that Odoo answers over XML-RPC and has the required apps installed.

Run with: uv run --env-file .env python -m mcp_odoo_server.healthcheck
"""

import os
import sys
import xmlrpc.client
from typing import Any, cast

REQUIRED_MODULES = ("account", "purchase", "stock")


def missing_modules(url: str, db: str, user: str, password: str) -> list[str]:
    """Return the required Odoo modules that are not installed."""
    common = xmlrpc.client.ServerProxy(f"{url}/xmlrpc/2/common")
    uid = common.authenticate(db, user, password, {})
    if not uid:
        raise PermissionError(f"Odoo rejected the login for user {user!r} on database {db!r}")

    models = xmlrpc.client.ServerProxy(f"{url}/xmlrpc/2/object")
    rows = cast(
        list[dict[str, Any]],
        models.execute_kw(
            db,
            uid,
            password,
            "ir.module.module",
            "search_read",
            [[["name", "in", list(REQUIRED_MODULES)], ["state", "=", "installed"]]],
            {"fields": ["name"]},
        ),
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
