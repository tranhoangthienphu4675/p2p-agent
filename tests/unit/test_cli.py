"""What the command line checks before it connects to anything."""

import pytest

from api import cli


@pytest.mark.parametrize("key", [None, ""])  # no line in .env, or the line of .env.example
def test_without_a_key_nothing_starts(key: str | None, monkeypatch: pytest.MonkeyPatch) -> None:
    def start(cache_dir: object) -> None:
        raise AssertionError("connected without a key")

    monkeypatch.setattr(cli, "open_service", start)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    if key is not None:
        monkeypatch.setenv("GEMINI_API_KEY", key)

    def call(*args: str) -> object:
        monkeypatch.setattr("sys.argv", ["api.cli", *args])
        with pytest.raises(SystemExit) as end:
            cli.main()
        return end.value.code

    by = ("--by", "kim", "--role", "MANAGER")
    for command in (["submit", "file"], ["continue", "run"], ["approve", "run:1", *by]):
        message = str(call(*command))
        assert message.startswith("GEMINI_API_KEY is not set.")
        assert "\n" not in message
    with pytest.raises(AssertionError, match="connected"):
        call("status", "run")  # reads the database only, so it needs no key
