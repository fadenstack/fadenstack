"""The service unit names the build that set it up.

Found on a lab node: an update installed the new build in ~/.local/bin and ran
it to rewrite the user unit. The unit's path came from PATH, where an older
copy in /usr/local/bin came first, so the unit kept starting the old build.
When that copy was removed, the agent stayed down after its next restart.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from faden_agent import __main__ as agent_main


def _executable(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n", encoding="utf-8")
    path.chmod(0o755)
    return path


def test_an_update_points_the_unit_at_the_build_it_installed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    installed = _executable(tmp_path / "home" / ".local" / "bin" / "faden-agent")
    stale = _executable(tmp_path / "usr" / "local" / "bin" / "faden-agent")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(installed))
    monkeypatch.setattr(agent_main.shutil, "which", lambda _name: str(stale))

    agent_bin = agent_main._agent_binary()

    assert agent_bin == str(installed)
    unit = agent_main._build_user_service_content(agent_bin, tmp_path / "agent.env")
    assert f"ExecStart={installed} run" in unit
    assert str(stale) not in unit


def test_a_package_install_still_uses_the_command_on_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    on_path = _executable(tmp_path / "venv" / "bin" / "faden-agent")
    monkeypatch.delattr(sys, "frozen", raising=False)
    monkeypatch.setattr(agent_main.shutil, "which", lambda _name: str(on_path))

    assert agent_main._agent_binary() == str(on_path)


def test_a_package_install_off_path_uses_its_own_script(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    script = _executable(tmp_path / "venv" / "bin" / "faden-agent")
    monkeypatch.delattr(sys, "frozen", raising=False)
    monkeypatch.setattr(agent_main.shutil, "which", lambda _name: None)
    monkeypatch.setattr(sys, "argv", [str(script), "start"])

    assert agent_main._agent_binary() == str(script.resolve())
