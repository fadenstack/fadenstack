"""``faden app-origins``: the list is the console's setting, read and stored through the backend (recorded)."""

from __future__ import annotations

from typing import Any

import pytest
from click.testing import CliRunner

from faden_cli.commands.app_origins import app_origins_group, normalise
from faden_cli.core import backend_tool


@pytest.mark.parametrize(
    ("raw", "origin"),
    [
        ("https://Cloud.Example.org/", "https://cloud.example.org"),
        ("https://cloud.example.org:443", "https://cloud.example.org"),
        ("http://localhost:80", "http://localhost"),
        ("https://cloud.example.org:8443", "https://cloud.example.org:8443"),
    ],
)
def test_an_origin_is_written_as_a_browser_sends_it(raw: str, origin: str) -> None:
    assert normalise(raw) == origin


class _Backend:
    def __init__(self, value: str | None, *, refuse: str | None = None) -> None:
        self.value = value
        self.refuse = refuse
        self.calls: list[list[str]] = []

    def __call__(self, args: list[str], **_: Any) -> dict[str, Any]:
        self.calls.append(args)
        if args[0] == "get-setting":
            return {"ok": True, "key": args[2], "value": self.value}
        if self.refuse:
            return {"ok": False, "error": self.refuse}
        self.value = args[4]
        return {"ok": True, "key": args[2], "value": args[4]}


def _run(monkeypatch: pytest.MonkeyPatch, backend: _Backend, *args: str) -> Any:
    monkeypatch.setattr(backend_tool, "run_backend_tool", backend)
    return CliRunner().invoke(app_origins_group, list(args))


def test_add_keeps_the_list_and_adds_the_new_origin(monkeypatch: pytest.MonkeyPatch) -> None:
    backend = _Backend("https://a.example.org")
    result = _run(monkeypatch, backend, "add", "https://Cloud.example.org/")
    assert result.exit_code == 0, result.output
    assert backend.value == "https://a.example.org,https://cloud.example.org"
    assert backend.calls[-1][:3] == ["set-setting", "--key", "api.app_origins"]


def test_add_of_a_listed_origin_changes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    backend = _Backend("https://cloud.example.org")
    result = _run(monkeypatch, backend, "add", "https://cloud.example.org")
    assert result.exit_code == 0
    assert [c[0] for c in backend.calls] == ["get-setting"]


def test_what_the_backend_refuses_is_not_stored(monkeypatch: pytest.MonkeyPatch) -> None:
    backend = _Backend("", refuse="Not an exact origin: 'https://*.example.org'.")
    result = _run(monkeypatch, backend, "add", "https://*.example.org")
    assert result.exit_code == 1
    assert "Nothing was changed" in result.output
    assert backend.value == ""


def test_remove_takes_the_origin_out(monkeypatch: pytest.MonkeyPatch) -> None:
    backend = _Backend("https://a.example.org,https://cloud.example.org")
    result = _run(monkeypatch, backend, "remove", "https://cloud.example.org/")
    assert result.exit_code == 0, result.output
    assert backend.value == "https://a.example.org"


def test_list_shows_the_stored_origins(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _run(monkeypatch, _Backend("https://cloud.example.org"), "list")
    assert result.exit_code == 0
    assert "https://cloud.example.org" in result.output
    empty = _run(monkeypatch, _Backend(None), "list")
    assert "No app websites are allowed" in empty.output
