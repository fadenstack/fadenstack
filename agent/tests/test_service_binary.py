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


def test_a_link_on_path_to_the_running_build_stays_the_units_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    build = _executable(tmp_path / "opt" / "faden" / "0.3.3" / "faden-agent")
    link = tmp_path / "bin" / "faden-agent"
    link.parent.mkdir()
    try:
        link.symlink_to(build)
    except OSError:
        pytest.skip("this account cannot make symbolic links here")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(build))  # PyInstaller resolves the link
    monkeypatch.setattr(agent_main.shutil, "which", lambda _name: str(link))

    assert agent_main._agent_binary() == str(link)


def test_another_copy_on_path_is_named(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    installed = _executable(tmp_path / "home" / ".local" / "bin" / "faden-agent")
    stale = _executable(tmp_path / "usr" / "local" / "bin" / "faden-agent")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(installed))
    monkeypatch.setattr(agent_main.shutil, "which", lambda _name: str(stale))

    agent_main._agent_binary()

    out = capsys.readouterr().out
    assert f"another file: {stale}" in out
    assert f"The service runs {installed}." in out


@pytest.mark.parametrize("path", ["/opt/faden agent/faden-agent", "/opt/100%/faden-agent", "/opt/$HOME/faden-agent"])
def test_a_path_systemd_would_split_or_expand_is_refused(monkeypatch: pytest.MonkeyPatch, path: str) -> None:
    monkeypatch.setattr(agent_main, "_IS_WINDOWS", False)

    problem = agent_main._service_binary_problem(path)

    assert problem is not None
    assert "cannot name that path" in problem


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes")
def test_a_file_in_a_folder_others_may_write_to_is_refused(tmp_path: Path) -> None:
    shared = tmp_path / "shared"
    shared.mkdir()
    shared.chmod(0o777)
    agent = _executable(shared / "faden-agent")

    problem = agent_main._service_binary_problem(str(agent))

    assert problem is not None
    assert f"every account may write to {shared}." in problem


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes")
def test_a_link_to_a_file_in_such_a_folder_is_refused(tmp_path: Path) -> None:
    shared = tmp_path / "shared"
    shared.mkdir()
    shared.chmod(0o777)
    agent = _executable(shared / "faden-agent")
    link = tmp_path / "bin" / "faden-agent"
    link.parent.mkdir()
    link.symlink_to(agent)

    problem = agent_main._service_binary_problem(str(link))

    assert problem is not None
    assert f"every account may write to {shared}." in problem


def test_a_relative_path_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(agent_main, "_IS_WINDOWS", False)

    problem = agent_main._service_binary_problem("bin/faden-agent")

    assert problem is not None
    assert "cannot name that path" in problem


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes")
def test_a_file_only_root_may_change_is_accepted() -> None:
    sh = Path("/bin/sh").resolve()

    assert agent_main._service_binary_problem(str(sh)) is None


def test_start_refuses_before_any_unit_is_written(monkeypatch: pytest.MonkeyPatch) -> None:
    written: list[str] = []
    monkeypatch.setattr(agent_main, "_IS_DARWIN", False)
    monkeypatch.setattr(agent_main, "_IS_WINDOWS", False)
    monkeypatch.setattr(agent_main, "_load_env_into_process", lambda: None)
    monkeypatch.setattr(agent_main, "_settle_model_store", lambda: None, raising=False)  # from the one-box merge on
    monkeypatch.setattr(
        agent_main, "_collect_env_lines", lambda: [f"{agent_main._ENV_PREFIX}BACKEND_URL=https://console.example"]
    )
    monkeypatch.setattr(agent_main, "_agent_binary", lambda **_k: "/opt/faden agent/faden-agent")
    for name in ("_cmd_start_linux_user", "_cmd_start_linux", "_cmd_start_windows"):
        monkeypatch.setattr(agent_main, name, lambda *_a, _n=name: written.append(_n))

    with pytest.raises(SystemExit) as exited:
        agent_main.cmd_start(user=True)

    assert exited.value.code == 1
    assert written == []


def test_join_refuses_before_it_stops_or_files_anything(monkeypatch: pytest.MonkeyPatch) -> None:
    done: list[str] = []
    monkeypatch.setattr(agent_main, "_IS_DARWIN", False)
    monkeypatch.setattr(agent_main, "_IS_WINDOWS", False)
    monkeypatch.setattr(agent_main, "_banner", lambda: None)
    monkeypatch.setattr(agent_main, "_agent_binary", lambda **_k: "/opt/faden agent/faden-agent")
    for name in ("_install_ca_file", "cmd_stop", "_membership_outcome", "_join_flow", "_save_env_file", "cmd_start"):
        monkeypatch.setattr(agent_main, name, lambda *_a, _n=name, **_k: done.append(_n))

    with pytest.raises(SystemExit) as exited:
        agent_main.cmd_join("https://console.example", user=True, ca_file="ca.crt")

    assert exited.value.code == 1
    assert done == []
