"""`faden-agent init` lets the agent's user run the updater's command lines as root, and nothing else.

System updates run apt and fwupdmgr through sudo. The rule names each of
those command lines with its arguments, so sudo refuses the same tools with
any other arguments. These tests drive the real updater, collect what it
runs through sudo, and compare that with the rule init writes. An earlier
init wrote a rule for apt and fwupdmgr with any arguments: init replaces
exactly that rule, and leaves any other file alone with a failing exit code.
The least privilege the updates need: ASVS 5.0 V13.2.2.
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Any

import pytest

from faden_agent import __main__ as agent_main
from faden_agent import system_updater

APT = "/usr/bin/apt"
FWUPDMGR = "/usr/bin/fwupdmgr"
VISUDO = "/usr/sbin/visudo"
TOOLS = {"apt": APT, "fwupdmgr": FWUPDMGR, "visudo": VISUDO}

RULE_FILE = str(agent_main._SUDOERS_FILE)
STAGED = str(agent_main._SUDOERS_STAGED)
WIDE = f"svc ALL=(ALL) NOPASSWD: {APT}, {FWUPDMGR}\n"


def _sudo_lines(monkeypatch: pytest.MonkeyPatch, manager: str = "apt") -> set[tuple[str, ...]]:
    """Every command line the updater runs through sudo, on a host with *manager* and fwupdmgr."""
    ran: list[tuple[str, ...]] = []

    async def run(cmd: list[str], *, timeout: int = 300) -> tuple[int, str]:
        ran.append(tuple(cmd))
        return 0, ""

    async def emit(_: dict[str, Any]) -> None:
        return None

    monkeypatch.setattr(system_updater, "_run", run)
    monkeypatch.setattr(system_updater, "_needs_sudo", lambda: True)
    monkeypatch.setattr(system_updater, "_has_fwupdmgr", lambda: True)
    monkeypatch.setattr(system_updater, "_detect_package_manager", lambda: manager)

    async def every_path() -> None:
        await system_updater.check_updates(emit)
        for upgrade in ("upgrade", "dist-upgrade"):
            for scope in ("all", "system", "firmware"):
                await system_updater.apply_updates(
                    emit, scope=scope, update_config={"upgrade_command": upgrade},
                )

    asyncio.run(every_path())
    return {cmd[1:] for cmd in ran if cmd[0] == "sudo"}


def _entries(rule: str) -> list[str]:
    head, _, commands = rule.partition(" NOPASSWD: ")
    assert head == "svc ALL=(root)"
    assert rule.endswith("\n") and rule.count("\n") == 1
    return commands.strip().split(", ")


@pytest.fixture
def tools(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    found = dict(TOOLS)
    monkeypatch.setattr(agent_main, "_system_tool", found.get)
    return found


def test_the_rule_is_exactly_what_the_updater_runs_through_sudo(
    monkeypatch: pytest.MonkeyPatch, tools: dict[str, str]
) -> None:
    ran = _sudo_lines(monkeypatch)
    assert ran == set(system_updater.SUDO_COMMANDS)
    assert len(system_updater.SUDO_COMMANDS) == 6

    rule = agent_main._sudoers_rule("svc")
    assert rule is not None
    allowed = set()
    for entry in _entries(rule):
        path, *args = entry.split(" ")
        assert path in (APT, FWUPDMGR)
        # sudo matches the arguments exactly; a wildcard or a bare tool would not.
        assert args and not any(ch in entry for ch in "*?[]\\,:=")
        allowed.add((Path(path).name, *args))
    assert allowed == ran


def test_dnf_and_yum_upgrades_are_the_only_lines_outside_the_rule(monkeypatch: pytest.MonkeyPatch) -> None:
    for manager in ("dnf", "yum"):
        outside = _sudo_lines(monkeypatch, manager) - set(system_updater.SUDO_COMMANDS)
        assert outside == {(manager, "upgrade", "-y", "--quiet")}


def test_the_staged_rule_is_a_file_sudo_skips() -> None:
    staged = agent_main._SUDOERS_STAGED
    assert staged.parent == agent_main._SUDOERS_FILE.parent
    assert "." in staged.name


def test_a_host_without_apt_gets_the_firmware_lines_only(tools: dict[str, str]) -> None:
    del tools["apt"]
    rule = agent_main._sudoers_rule("svc")
    assert rule is not None
    assert _entries(rule) == [
        f"{FWUPDMGR} refresh --force",
        f"{FWUPDMGR} get-updates",
        f"{FWUPDMGR} update -y --no-reboot-check",
    ]


def test_a_host_with_neither_tool_gets_no_rule(tools: dict[str, str]) -> None:
    del tools["apt"], tools["fwupdmgr"]
    assert agent_main._sudoers_rule("svc") is None


class _Stat:
    def __init__(self, uid: int, mode: int) -> None:
        self.st_uid = uid
        self.st_mode = mode


FILE_OK = _Stat(0, 0o100755)
DIR_OK = _Stat(0, 0o040755)


@pytest.mark.parametrize(
    ("found", "real", "file", "folder", "expected"),
    [
        (APT, APT, FILE_OK, DIR_OK, APT),
        ("/bin/apt", APT, FILE_OK, DIR_OK, APT),  # named by its real path
        (APT, APT, _Stat(1000, 0o100755), DIR_OK, None),  # somebody else's copy
        (APT, APT, _Stat(0, 0o100775), DIR_OK, None),  # group may change it
        (APT, APT, _Stat(0, 0o100757), DIR_OK, None),  # anyone may change it
        (APT, APT, FILE_OK, _Stat(0, 0o041777), None),  # anyone may swap it
        (APT, APT, FILE_OK, _Stat(1000, 0o040755), None),
        (APT, "/home/x/apt", FILE_OK, _Stat(1000, 0o040755), None),  # a link out of the system
        ("/usr/bin/a pt", "/usr/bin/a pt", FILE_OK, DIR_OK, None),  # would split in the rule
        ("/usr/bin/apt,x", "/usr/bin/apt,x", FILE_OK, DIR_OK, None),
        (None, None, FILE_OK, DIR_OK, None),
    ],
)
def test_the_rule_names_only_a_copy_that_only_root_can_change(
    monkeypatch: pytest.MonkeyPatch,
    found: str | None,
    real: str | None,
    file: _Stat,
    folder: _Stat,
    expected: str | None,
) -> None:
    searched: list[str | None] = []

    def which(name: str, path: str | None = None) -> str | None:
        searched.append(path)
        return found

    def stat(path: str) -> _Stat:
        assert path in (real, real.rsplit("/", 1)[0])
        return file if path == real else folder

    with monkeypatch.context() as m:
        m.setattr(agent_main.shutil, "which", which)
        m.setattr(agent_main.os.path, "realpath", lambda _: real)
        m.setattr(agent_main.os.path, "dirname", lambda p: p.rsplit("/", 1)[0])
        m.setattr(agent_main.os, "stat", stat)
        got = agent_main._system_tool("apt")
    assert got == expected
    # Never somebody's PATH, where a copy they can write could come first.
    assert searched == ["/usr/sbin:/usr/bin:/sbin:/bin"]


@pytest.mark.parametrize(
    ("text", "user", "wide"),
    [
        (WIDE, "svc", True),
        (f"svc ALL=(ALL) NOPASSWD: {APT}\n", "svc", True),
        (f"svc ALL=(ALL) NOPASSWD: {FWUPDMGR}", "svc", True),
        (WIDE, "other", False),
        (f"svc ALL=(ALL) NOPASSWD: {APT}, /bin/sh\n", "svc", False),
        (f"svc ALL=(ALL) NOPASSWD: {APT}\nsvc ALL=(ALL) ALL\n", "svc", False),
        (f"# kept by hand\n{WIDE}", "svc", False),
        (f"svc ALL=(ALL) NOPASSWD: {APT} install *\n", "svc", False),
        ("", "svc", False),
    ],
)
def test_only_the_earlier_rule_counts_as_ours(text: str, user: str, wide: bool) -> None:
    assert agent_main._is_wide_rule(text, user) is wide


class _Root:
    """/etc as root sees it, and the commands init runs there."""

    def __init__(self, files: dict[str, str] | None = None, *, visudo_rc: int = 0, tamper: bool = False):
        self.files = dict(files or {})
        self.visudo_rc = visudo_rc
        self.tamper = tamper
        self.calls: list[list[str]] = []

    def run_cmd(self, cmd: list[str], *, check: bool = True, quiet: bool = False) -> int:
        self.calls.append(cmd)
        assert cmd[0] == "sudo", cmd  # every step needs root
        args = cmd[1:]
        if args[0] == "install":
            assert args[1:3] == ["-m", "0440"] and args[-1] == STAGED, cmd
            text = Path(args[-2]).read_text(encoding="utf-8")
            # Somebody swaps the temporary file between writing and installing.
            self.files[args[-1]] = text + ("svc ALL=(ALL) ALL\n" if self.tamper else "")
            return 0
        if args[0] == VISUDO:
            assert args[1:] == ["-c", "-f", STAGED]
            return self.visudo_rc
        if args[0] == "mv":
            assert args[-2:] == [STAGED, RULE_FILE], cmd
            self.files[args[-1]] = self.files.pop(args[-2])
            return 0
        if args[0] == "rm":
            self.files.pop(args[-1], None)
            return 0
        raise AssertionError(f"unexpected command: {cmd}")

    def read(self, sudo: list[str], path: Path) -> str | None:
        return self.files.get(str(path))


@pytest.fixture
def host(monkeypatch: pytest.MonkeyPatch, tools: dict[str, str]) -> Any:
    monkeypatch.setattr(agent_main, "_IS_WINDOWS", False)
    monkeypatch.setattr(agent_main, "_require_linux", lambda: None)
    monkeypatch.setattr(agent_main, "_sudo_prefix", lambda: ["sudo"])
    monkeypatch.setattr(agent_main, "_resolve_service_user", lambda: ("svc", "svc", "/home/svc"))

    def make(files: dict[str, str] | None = None, **kw: Any) -> _Root:
        root = _Root(files, **kw)
        monkeypatch.setattr(agent_main, "_run_cmd", root.run_cmd)
        monkeypatch.setattr(agent_main, "_read_as_root", root.read)
        return root

    return make


def _rule() -> str:
    rule = agent_main._sudoers_rule("svc")
    assert rule is not None
    return rule


def test_init_installs_the_exact_rule(host: Any, capsys: pytest.CaptureFixture[str]) -> None:
    root = host()
    agent_main.cmd_init()
    assert root.files == {RULE_FILE: _rule()}
    out = capsys.readouterr().out
    assert f"Installed {RULE_FILE}" in out
    assert f"{APT} full-upgrade -y" in out


def test_init_replaces_the_wider_rule_an_earlier_init_wrote(
    host: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    root = host({RULE_FILE: WIDE})
    agent_main.cmd_init()
    assert root.files == {RULE_FILE: _rule()}
    assert f"Replaced the wider rule in {RULE_FILE}" in capsys.readouterr().out


def test_init_leaves_an_up_to_date_rule_alone(host: Any, capsys: pytest.CaptureFixture[str]) -> None:
    root = host({RULE_FILE: _rule()})
    agent_main.cmd_init()
    assert root.calls == []
    out = capsys.readouterr().out
    assert "is up to date" in out
    assert "Host initialisation complete" in out


def _init_fails() -> None:
    with pytest.raises(SystemExit) as stop:
        agent_main.cmd_init()
    assert stop.value.code == 1


@pytest.mark.parametrize(
    "text",
    [
        WIDE.replace("svc", "other"),  # another user's rule
        f"svc ALL=(ALL) NOPASSWD: {APT}, /usr/bin/docker\n",
        "",  # could not be read
    ],
)
def test_init_leaves_a_file_it_did_not_write_alone(
    host: Any, capsys: pytest.CaptureFixture[str], text: str
) -> None:
    root = host({RULE_FILE: text})
    _init_fails()
    assert root.files == {RULE_FILE: text}
    assert root.calls == []
    err = capsys.readouterr().err
    assert "left as it is" in err
    assert _rule().strip() in err


def test_a_rule_that_fails_visudo_is_never_put_in_place(
    host: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    root = host({RULE_FILE: WIDE}, visudo_rc=1)
    _init_fails()
    assert root.files == {RULE_FILE: WIDE}
    assert "Failed to install" in capsys.readouterr().err


def test_a_rule_changed_on_its_way_is_never_put_in_place(
    host: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    root = host(tamper=True)
    _init_fails()
    assert root.files == {}
    assert not any(cmd[1] == VISUDO for cmd in root.calls)
    assert "Failed to install" in capsys.readouterr().err


def test_without_sudo_there_is_no_rule(
    host: Any, tools: dict[str, str], capsys: pytest.CaptureFixture[str]
) -> None:
    del tools["visudo"]
    root = host()
    agent_main.cmd_init()
    assert root.files == {}
    assert root.calls == []
    assert "sudo is not installed" in capsys.readouterr().out


def test_reading_as_root_tells_missing_from_unreadable(monkeypatch: pytest.MonkeyPatch) -> None:
    class Done:
        def __init__(self, returncode: int, stdout: str = "") -> None:
            self.returncode = returncode
            self.stdout = stdout

    def answers(test_rc: int, cat_rc: int, text: str = "") -> list[list[str]]:
        seen: list[list[str]] = []

        def run(cmd: list[str], **_: Any) -> Done:
            seen.append(cmd)
            return Done(test_rc) if "test" in cmd else Done(cat_rc, text)

        monkeypatch.setattr(agent_main.subprocess, "run", run)
        return seen

    path = agent_main._SUDOERS_FILE
    answers(1, 0)
    assert agent_main._read_as_root(["sudo"], path) is None
    seen = answers(0, 0, WIDE)
    assert agent_main._read_as_root(["sudo"], path) == WIDE
    assert seen == [["sudo", "test", "-e", str(path)], ["sudo", "cat", "--", str(path)]]
    answers(0, 1)
    assert agent_main._read_as_root([], path) == ""


@pytest.mark.skipif(os.name == "nt", reason="the rule's path check needs a POSIX file")
def test_a_real_system_tool_passes_the_check() -> None:
    # /bin/sh exists on every POSIX host, owned by root in a folder only root writes.
    sh = agent_main._system_tool("sh")
    assert sh is not None
    assert sh == os.path.realpath(sh) and sh.startswith("/")
