"""Minimal Odoo XML-RPC client. Every Odoo read or write in this project goes through it."""

import http.client
import os
import time
import xmlrpc.client
from decimal import Decimal
from typing import Any, Self

from mcp_odoo_server.errors import ToolFailure

TIMEOUT_SECONDS = 20.0
MAX_RETRIES = 2
BACKOFF_SECONDS = 0.5
# A write may have succeeded even though its answer was lost, so only reads are retried.
READ_METHODS = frozenset({"fields_get", "read", "search", "search_count", "search_read"})


class _Transport(xmlrpc.client.Transport):
    def make_connection(self, host: Any) -> http.client.HTTPConnection:
        connection = super().make_connection(host)
        connection.timeout = TIMEOUT_SECONDS
        return connection


class _SafeTransport(xmlrpc.client.SafeTransport):
    def make_connection(self, host: Any) -> http.client.HTTPSConnection:
        connection = super().make_connection(host)
        connection.timeout = TIMEOUT_SECONDS
        return connection


class OdooClient:
    """Safe to share between threads: every call opens its own connection."""

    def __init__(self, url: str, db: str, user: str, password: str) -> None:
        self._url = url
        uid = self._call("common", "authenticate", (db, user, password, {}), retry=True)
        if not uid:
            raise PermissionError(f"Odoo rejected the login for user {user!r} on database {db!r}")
        self._login = (db, uid, password)

    @classmethod
    def from_env(cls) -> Self:
        names = ("ODOO_URL", "ODOO_DB", "ODOO_USER", "ODOO_PASSWORD")
        return cls(*(os.environ[name] for name in names))

    def execute(self, model: str, method: str, *args: Any, **kwargs: Any) -> Any:
        params = (*self._login, model, method, list(args), kwargs)
        return self._call("object", "execute_kw", params, retry=method in READ_METHODS)

    def search_read(
        self, model: str, domain: list[Any], fields: list[str], **options: Any
    ) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = self.execute(
            model, "search_read", domain, fields=fields, **options
        )
        return rows

    def _call(self, service: str, method: str, params: tuple[Any, ...], *, retry: bool) -> Any:
        attempts = 1 + (MAX_RETRIES if retry else 0)
        for attempt in range(1, attempts + 1):
            try:
                return self._send(service, method, params)
            except xmlrpc.client.Fault as fault:
                # Odoo answered; asking again gives the same answer. The last line has the cause.
                cause = fault.faultString.strip().splitlines()[-1][:300]
                raise ToolFailure("ODOO_RPC_ERROR", cause) from fault
            except TimeoutError as error:
                failure = ToolFailure("ODOO_RPC_TIMEOUT", f"no answer in {TIMEOUT_SECONDS} s")
                failure.__cause__ = error
            except (OSError, http.client.HTTPException, xmlrpc.client.ProtocolError) as error:
                failure = ToolFailure(
                    "ODOO_RPC_ERROR", f"connection failed: {type(error).__name__}"
                )
                failure.__cause__ = error
            if attempt < attempts:
                time.sleep(BACKOFF_SECONDS * 2 ** (attempt - 1))
        raise failure

    def _send(self, service: str, method: str, params: tuple[Any, ...]) -> Any:
        transport = _SafeTransport() if self._url.startswith("https:") else _Transport()
        url = f"{self._url}/xmlrpc/2/{service}"
        with xmlrpc.client.ServerProxy(url, transport=transport) as proxy:
            return getattr(proxy, method)(*params)


def to_decimal(value: float) -> Decimal:
    """Odoo sends amounts as floats; the shortest text form is the amount it stored."""
    return Decimal(str(value))
