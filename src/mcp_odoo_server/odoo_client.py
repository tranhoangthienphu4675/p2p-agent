"""Minimal Odoo XML-RPC client. Every Odoo read or write in this project goes through it."""

import os
import xmlrpc.client
from typing import Any, Self


class OdooClient:
    def __init__(self, url: str, db: str, user: str, password: str) -> None:
        common = xmlrpc.client.ServerProxy(f"{url}/xmlrpc/2/common")
        uid = common.authenticate(db, user, password, {})
        if not uid:
            raise PermissionError(f"Odoo rejected the login for user {user!r} on database {db!r}")
        self._models = xmlrpc.client.ServerProxy(f"{url}/xmlrpc/2/object")
        self._login = (db, uid, password)

    @classmethod
    def from_env(cls) -> Self:
        names = ("ODOO_URL", "ODOO_DB", "ODOO_USER", "ODOO_PASSWORD")
        return cls(*(os.environ[name] for name in names))

    def execute(self, model: str, method: str, *args: Any, **kwargs: Any) -> Any:
        return self._models.execute_kw(*self._login, model, method, list(args), kwargs)

    def search_read(
        self, model: str, domain: list[Any], fields: list[str], **options: Any
    ) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = self.execute(
            model, "search_read", domain, fields=fields, **options
        )
        return rows
