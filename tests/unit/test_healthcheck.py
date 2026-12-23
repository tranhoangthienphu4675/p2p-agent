import xmlrpc.client
from typing import Any

import pytest

from mcp_odoo_server.healthcheck import missing_modules


class FakeProxy:
    uid: int | bool = 2
    installed: tuple[str, ...] = ()

    def __init__(self, url: str, transport: Any = None) -> None:
        self.url = url

    def __enter__(self) -> "FakeProxy":
        return self

    def __exit__(self, *args: Any) -> None:
        pass

    def authenticate(self, *args: Any) -> int | bool:
        return self.uid

    def execute_kw(self, *args: Any) -> list[dict[str, str]]:
        return [{"name": name} for name in self.installed]


@pytest.fixture
def proxy(monkeypatch: pytest.MonkeyPatch) -> type[FakeProxy]:
    class Proxy(FakeProxy):
        pass

    monkeypatch.setattr(xmlrpc.client, "ServerProxy", Proxy)
    return Proxy


def test_reports_modules_that_are_not_installed(proxy: type[FakeProxy]) -> None:
    proxy.installed = ("account",)
    assert missing_modules("http://odoo", "db", "u", "p") == ["purchase", "stock"]


def test_rejected_login_raises(proxy: type[FakeProxy]) -> None:
    proxy.uid = False
    with pytest.raises(PermissionError):
        missing_modules("http://odoo", "db", "u", "p")
