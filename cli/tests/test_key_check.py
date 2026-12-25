"""The key check the CLI runs in the services: their answers read, and what each answer means.

``python -m faden_<service>.tools.check_keys`` prints one JSON line. A wrong key, a tool missing from an older
image and a service that is not running are three different things: only the first is a failure of the keys,
and only a full pass writes the key record (core/key_check.py).
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from faden_cli.core import key_check, key_record
from faden_cli.core.key_check import run as real_run  # before conftest answers `run` for every test


def _runner(answers: dict[str, tuple[int, str, str]]):  # noqa: ANN202
    calls: list[list[str]] = []

    def run(cmd: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        code, out, err = answers[cmd[2]]
        return subprocess.CompletedProcess(cmd, code, out, err)

    run.calls = calls  # type: ignore[attr-defined]
    return run


OK = (0, json.dumps({"ok": True, "keys": {"K": {"opened": ["t.c"], "empty": [], "failed": []}}}) + "\n", "")


@pytest.fixture(autouse=True)
def docker_on_path(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(key_check.shutil, "which", lambda name: "docker")


def test_every_key_opening_its_data_passes() -> None:
    runner = _runner({"faden-backend": OK, "faden-gateway": OK})
    result = real_run([], runner=runner)
    assert result.ok and result.complete and result.passed == ["faden-backend", "faden-gateway"]
    assert [c[2] for c in runner.calls] == ["faden-backend", "faden-gateway"], "MCP only with its module on"
    assert runner.calls[0] == ["docker", "exec", "faden-backend", "python", "-m", "faden_backend.tools.check_keys"]


def test_mcp_is_checked_when_its_module_is_on() -> None:
    runner = _runner({"faden-backend": OK, "faden-gateway": OK, "faden-mcp": OK})
    assert real_run(["mcp"], runner=runner).passed == ["faden-backend", "faden-gateway", "faden-mcp"]


def test_a_key_that_does_not_open_its_data_fails_and_names_key_and_columns() -> None:
    wrong = (1, json.dumps({"ok": False, "keys": {
        "FADEN_GATEWAY_ENCRYPTION_KEY": {"opened": [], "empty": [], "failed": ["chat_message.content"]},
    }, "error": "x"}), "")
    result = real_run([], runner=_runner({"faden-backend": OK, "faden-gateway": wrong}))
    assert not result.ok and not result.complete
    assert result.failed == [
        "faden-gateway: FADEN_GATEWAY_ENCRYPTION_KEY does not open what it sealed (chat_message.content)"
    ]


def test_a_refused_key_is_a_failure_with_the_tools_reason() -> None:
    refused = (1, json.dumps({"ok": False, "error": "FADEN_BACKEND_SETTINGS_MASTER_KEY is a placeholder"}), "")
    result = real_run([], runner=_runner({"faden-backend": refused, "faden-gateway": OK}))
    assert result.failed == ["faden-backend: FADEN_BACKEND_SETTINGS_MASTER_KEY is a placeholder"]


def test_an_image_without_the_tool_is_not_checked_and_not_a_failure() -> None:
    older = (1, "", "/usr/bin/python: No module named faden_backend.tools.check_keys\n")
    result = real_run([], runner=_runner({"faden-backend": older, "faden-gateway": OK}))
    assert result.ok and not result.complete
    assert result.no_tool == ["faden-backend"]
    assert "older than this faden" in result.lines()[0]


def test_a_service_that_is_not_running_fails_the_check() -> None:
    down = (1, "", "Error response from daemon: container abc is not running\n")
    result = real_run([], runner=_runner({"faden-backend": OK, "faden-gateway": down}))
    assert not result.ok and result.not_running == ["faden-gateway"]


def test_garbage_is_a_failure() -> None:
    result = real_run([], runner=_runner({"faden-backend": (139, "Segmentation fault", ""), "faden-gateway": OK}))
    assert not result.ok and "gave no answer (exit 139)" in result.failed[0]


def test_the_record_is_written_only_after_a_full_pass(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env_path = tmp_path / ".env"
    env_path.write_text("FADEN_BACKEND_SETTINGS_MASTER_KEY=m\n", encoding="utf-8")
    monkeypatch.setattr(key_check, "run", lambda profiles, runner=None: real_run(profiles, runner=runner))

    key_check.check_and_record(env_path, [], runner=_runner({"faden-backend": OK, "faden-gateway": OK}))
    assert key_record.state(env_path) == "fresh"


def test_the_step_says_what_to_do_when_the_keys_fail(capsys: pytest.CaptureFixture[str],
                                                     monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    env_path = tmp_path / ".env"
    env_path.write_text("A=1\n", encoding="utf-8")
    monkeypatch.setattr(key_check, "run", lambda *a, **k: key_check.Result(failed=["faden-backend: K does not open"]))
    assert key_check.step(env_path, []) is False
    out = capsys.readouterr().out
    assert "K does not open" in out and ".env.bak" in out
    assert key_record.state(env_path) == "missing"
