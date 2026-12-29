"""`faden-agent init` lets the agent's user run the updater's command lines as root, and nothing else.

System updates run apt-get, dnf or yum, fwupdmgr and the reboot through
sudo. The rule names each of those command lines with its arguments, so sudo
refuses the same programs with any other arguments; apt-get runs through
programs init writes, which the rule names without arguments. These tests drive the
real updater, collect what it runs through sudo, and compare that with the
rule init writes. An earlier init wrote a rule for apt and fwupdmgr with any
arguments: init replaces exactly that rule, and leaves any other file alone
with a failing exit code. The least privilege the updates need: ASVS 5.0
V13.2.2.
"""

from __future__ import annotations

import asyncio
import os
import re
from pathlib import Path, PurePosixPath
from typing import Any

import pytest

from faden_agent import __main__ as agent_main
from faden_agent import system_updater

APT = "/usr/bin/apt"
APT_GET = "/usr/bin/apt-get"
FWUPDMGR = "/usr/bin/fwupdmgr"
SYSTEMCTL = "/usr/bin/systemctl"
VISUDO = "/usr/sbin/visudo"
LIBEXEC = "/opt/faden-agent/libexec"
WRAPPERS = {name: f"{LIBEXEC}/{name}" for name in ("apt-update", "apt-upgrade", "apt-dist-upgrade")}
TOOLS = {
    "apt-get": APT_GET,
    "dnf": "/usr/bin/dnf",
    "yum": "/usr/bin/yum",
    "fwupdmgr": FWUPDMGR,
    "systemctl": SYSTEMCTL,
    "visudo": VISUDO,
}

RULE_FILE = str(agent_main._SUDOERS_FILE)
STAGED = str(agent_main._SUDOERS_STAGED)
WIDE = f"svc ALL=(ALL) NOPASSWD: {APT}, {FWUPDMGR}\n"


@pytest.fixture
def tools(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    found = dict(TOOLS)
    monkeypatch.setattr(system_updater, "system_tool", found.get)
    # The programs init writes, in place on a host with apt-get.
    monkeypatch.setattr(system_updater, "wrapper", lambda name: WRAPPERS[name] if found.get("apt-get") else None)
    return found


def _sudo_lines(monkeypatch: pytest.MonkeyPatch, manager: str = "apt") -> set[tuple[str, ...]]:
    """Every command line the updater runs through sudo, on a host with *manager* and fwupdmgr.

    Every step works and the system asks for a reboot, so every line runs.
    """
    ran: list[tuple[str, ...]] = []

    async def run(cmd: list[str], *, timeout: int = 300, env: dict[str, str] | None = None) -> tuple[int, str]:
        ran.append(tuple(cmd))
        return 0, ""

    async def emit(_: dict[str, Any]) -> None:
        return None

    monkeypatch.setattr(system_updater, "_run", run)
    monkeypatch.setattr(system_updater, "_on_linux", lambda: True)
    monkeypatch.setattr(system_updater, "_needs_sudo", lambda: True)
    monkeypatch.setattr(system_updater, "_has_fwupdmgr", lambda: True)
    monkeypatch.setattr(system_updater, "_detect_package_manager", lambda: manager)
    monkeypatch.setattr(system_updater, "_reboot_required", lambda: True)

    async def every_path() -> None:
        assert "error" not in await system_updater.check_updates(emit)
        for upgrade in ("upgrade", "dist-upgrade"):
            for scope in ("all", "system", "firmware"):
                result = await system_updater.apply_updates(
                    emit, scope=scope,
                    update_config={"upgrade_command": upgrade, "reboot_policy": "if_required"},
                )
                assert "error" not in result, result

    asyncio.run(every_path())
    # Never without -n: a line sudo does not allow fails at once instead of waiting for a password.
    assert not [cmd for cmd in ran if cmd[0] == "sudo" and cmd[1] != "-n"]
    return {cmd[2:] for cmd in ran if cmd[0] == "sudo"}


def _entries(rule: str) -> list[tuple[str, ...]]:
    """The rule's command lines, each as the words sudo compares, with sudoers' escapes undone."""
    defaults, _, entry_line = rule.partition("\n")
    assert defaults == 'Defaults:svc secure_path="/usr/sbin:/usr/bin:/sbin:/bin"'
    head, _, commands = entry_line.partition(" NOPASSWD: ")
    assert head == "svc ALL=(root)"
    assert rule.endswith("\n") and rule.count("\n") == 2
    lines = []
    for entry in commands.strip().split(", "):
        # "" after a program: only without arguments. A program alone would allow any.
        bare = entry.endswith(' ""')
        entry = entry.removesuffix(' ""')
        # sudoers reads , : = and \ in an argument as syntax unless a backslash comes first.
        assert not re.search(r"(?<!\\)[,:=]", entry), entry
        # sudo matches the arguments exactly; a wildcard would not.
        assert not any(ch in entry for ch in "*?[]\""), entry
        words = tuple(re.sub(r"\\(.)", r"\1", word) for word in entry.split(" "))
        assert (len(words) == 1) is bare, entry
        lines.append(words)
    return lines


def test_the_rule_is_exactly_what_the_updater_runs_through_sudo(
    monkeypatch: pytest.MonkeyPatch, tools: dict[str, str]
) -> None:
    ran = {manager: _sudo_lines(monkeypatch, manager) for manager in ("apt", "dnf", "yum")}
    rule = system_updater.sudo_rule("svc")
    assert rule is not None
    allowed = _entries(rule)
    assert len(allowed) == len(set(allowed)) == len(system_updater.SUDO_COMMANDS) == 9
    assert set(allowed) == ran["apt"] | ran["dnf"] | ran["yum"]
    for line in allowed:
        # Each program by its path, never a bare name sudo would look up.
        assert line[0] in TOOLS.values() or line[0] in WRAPPERS.values()
        assert all(word.startswith("/") for word in line if Path(word).name in TOOLS)
    # apt-get runs through the programs init writes, which take no arguments.
    assert {line for line in allowed if APT_GET in line} == set()
    assert {(path,) for path in WRAPPERS.values()} <= set(allowed)
    assert (SYSTEMCTL, "reboot") in allowed


def test_no_rule_line_names_env_or_gives_apt_get_words(tools: dict[str, str]) -> None:
    # On some systems env is one name of a multi-call binary: sudo matches a rule by the program's
    # file, so a line naming it would allow that file's other names too. And sudo compares the
    # arguments as one string joined with spaces, so words given through sudo can be regrouped.
    tools["env"] = "/usr/bin/env"
    rule = system_updater.sudo_rule("svc")
    assert rule is not None
    assert "env" not in rule.replace("NOPASSWD", "")
    entries = _entries(rule)
    assert [line for line in entries if line[0] in WRAPPERS.values()] == [(p,) for p in WRAPPERS.values()]
    assert f'{WRAPPERS["apt-update"]} ""' in rule


@pytest.mark.parametrize(("name", "words"), [
    ("apt-update", "-q update"),
    ("apt-upgrade", "-q -y -o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold upgrade"),
    ("apt-dist-upgrade", "-q -y -o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold dist-upgrade"),
])
def test_each_apt_program_sets_the_environment_and_runs_apt_get_with_fixed_words(
    tools: dict[str, str], name: str, words: str,
) -> None:
    text = system_updater.wrapper_text(name)
    assert text is not None
    lines = text.splitlines()
    assert lines[0] == "#!/bin/sh"
    assert lines[1].startswith("# ")
    # apt-get never asks, and what it starts comes from the system directories, whatever sudo kept.
    assert lines[2] == "export PATH=/usr/sbin:/usr/bin:/sbin:/bin LC_ALL=C DEBIAN_FRONTEND=noninteractive"
    assert lines[3] == f"exec {APT_GET} {words}"
    assert len(lines) == 4 and text.endswith("\n")
    # Nothing of its caller: no argument, no variable, no command substitution.
    assert not any(ch in text for ch in "$`")


def test_a_host_without_apt_get_gets_no_apt_program(tools: dict[str, str]) -> None:
    del tools["apt-get"]
    assert all(system_updater.wrapper_text(name) is None for name in system_updater.APT_ACTIONS)


def test_each_package_manager_runs_only_its_own_upgrade(
    monkeypatch: pytest.MonkeyPatch, tools: dict[str, str]
) -> None:
    upgrades = {"apt": WRAPPERS["apt-upgrade"], "dnf": "/usr/bin/dnf", "yum": "/usr/bin/yum"}
    for manager, program in upgrades.items():
        others = {*WRAPPERS.values(), *upgrades.values()} - ({*WRAPPERS.values()} if manager == "apt" else {program})
        lines = _sudo_lines(monkeypatch, manager)
        assert any(program in line for line in lines)
        assert not any(set(line) & others for line in lines)


def test_the_staged_rule_is_a_file_sudo_skips() -> None:
    staged = agent_main._SUDOERS_STAGED
    assert staged.parent == agent_main._SUDOERS_FILE.parent
    assert "." in staged.name


def test_a_host_without_a_package_manager_gets_the_firmware_lines_and_the_reboot(tools: dict[str, str]) -> None:
    del tools["apt-get"], tools["dnf"], tools["yum"]
    rule = system_updater.sudo_rule("svc")
    assert rule is not None
    assert _entries(rule) == [
        (FWUPDMGR, "refresh", "--force"),
        (FWUPDMGR, "get-updates"),
        (FWUPDMGR, "update", "-y", "--no-reboot-check"),
        (SYSTEMCTL, "reboot"),
    ]


def test_a_host_with_neither_tool_gets_no_rule(tools: dict[str, str]) -> None:
    del tools["apt-get"], tools["dnf"], tools["yum"], tools["fwupdmgr"]
    # The reboot alone is no reason for a rule: it only follows an update.
    assert system_updater.sudo_rule("svc") is None


def test_a_host_where_one_program_resolves_to_another_gets_each_line_once(tools: dict[str, str]) -> None:
    tools["yum"] = tools["dnf"] = "/usr/bin/dnf-3"  # yum and dnf are links to one program
    del tools["apt-get"]
    rule = system_updater.sudo_rule("svc")
    assert rule is not None
    assert _entries(rule).count(("/usr/bin/dnf-3", "-y", "-q", "upgrade")) == 1


class _Stat:
    def __init__(self, uid: int, mode: int, nlink: int = 1) -> None:
        self.st_uid = uid
        self.st_mode = mode
        self.st_nlink = nlink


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
        m.setattr(system_updater.shutil, "which", which)
        m.setattr(system_updater.os.path, "realpath", lambda _: real)
        m.setattr(system_updater.os.path, "dirname", lambda p: p.rsplit("/", 1)[0])
        m.setattr(system_updater.os, "stat", stat)
        got = system_updater.system_tool("apt")
    assert got == expected
    # Never somebody's PATH, where a copy they can write could come first.
    assert searched == ["/usr/sbin:/usr/bin:/sbin:/bin"]


@pytest.mark.parametrize(
    ("stats", "real", "expected"),
    [
        ({}, None, True),
        ({"/opt": _Stat(0, 0o042775)}, None, False),  # a group may swap the folders below
        ({"/opt/faden-agent": _Stat(1000, 0o040755)}, None, False),  # somebody else's folder
        ({"/": _Stat(0, 0o041777)}, None, False),
        ({LIBEXEC + "/apt-update": _Stat(0, 0o100775)}, None, False),  # a group may change it
        ({LIBEXEC + "/apt-update": _Stat(0, 0o100757)}, None, False),
        ({}, "/var/opt/faden-agent/libexec/apt-update", False),  # a link on the way
    ],
)
def test_only_a_program_only_root_can_change_counts(
    monkeypatch: pytest.MonkeyPatch, stats: dict[str, _Stat], real: str | None, expected: bool,
) -> None:
    path = WRAPPERS["apt-update"]

    def lstat(part: str) -> _Stat:
        assert part == path or path.startswith(part.rstrip("/") + "/"), part
        return stats.get(part, FILE_OK if part == path else DIR_OK)

    with monkeypatch.context() as m:
        m.setattr(system_updater.os.path, "realpath", lambda p: real or p)
        m.setattr(system_updater.os.path, "dirname", lambda p: p.rsplit("/", 1)[0] or "/")
        m.setattr(system_updater.os, "lstat", lstat)
        assert system_updater.root_only(path) is expected


def test_an_apt_program_counts_only_when_it_is_what_this_agent_writes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.setattr(system_updater, "system_tool", TOOLS.get)
    monkeypatch.setattr(system_updater, "WRAPPER_DIR", str(tmp_path))
    monkeypatch.setattr(system_updater, "root_only", lambda p: True)
    monkeypatch.setattr(system_updater.os, "access", lambda p, mode: True)
    expected = system_updater.wrapper_text("apt-update")
    assert expected is not None
    program = tmp_path / "apt-update"
    assert system_updater.wrapper("apt-update") is None  # none written yet
    program.write_bytes(expected.encode())
    assert system_updater.wrapper("apt-update") == f"{tmp_path}/apt-update"
    for other in (expected.replace("-q update", "-q upgrade"), expected + "id\n", expected.replace("\n", "\r\n")):
        program.write_bytes(other.encode())
        assert system_updater.wrapper("apt-update") is None, other
    program.write_bytes(expected.encode())
    monkeypatch.setattr(system_updater, "root_only", lambda p: False)
    assert system_updater.wrapper("apt-update") is None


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


#: The folders of a fresh host: the programs' folder does not exist yet.
HOST_DIRS = frozenset({"/", "/opt"})


class _Root:
    """The host's files as root sees them, and the commands init runs there."""

    def __init__(
        self, files: dict[str, str] | None = None, *, visudo_rc: int = 0, tamper: str | None = None,
        dirs: frozenset[str] = HOST_DIRS, writable: frozenset[str] = frozenset(),
    ):
        self.files = dict(files or {})
        self.dirs = set(dirs)
        self.writable = writable  # folders others than root may change
        self.modes: dict[str, str] = {}
        self.visudo_rc = visudo_rc
        self.tamper = tamper
        self.calls: list[list[str]] = []

    def run_cmd(self, cmd: list[str], *, check: bool = True, quiet: bool = False) -> int:
        self.calls.append(cmd)
        assert cmd[0] == "sudo", cmd  # every step needs root
        args = cmd[1:]
        if args[:2] == ["install", "-d"]:
            assert args[2:4] == ["-m", "0755"] and str(PurePosixPath(args[4]).parent) in self.dirs, cmd
            self.dirs.add(args[4])
            return 0
        if args[0] == "install":
            staged = args[-1]
            assert args[1] == "-m" and staged.endswith(".new"), cmd
            assert args[2] == ("0440" if staged == STAGED else "0755"), cmd
            text = Path(args[-2]).read_text(encoding="utf-8")
            # Somebody swaps the temporary file between writing and installing.
            self.files[staged] = text + ("svc ALL=(ALL) ALL\n" if staged == self.tamper else "")
            self.modes[staged] = args[2]
            return 0
        if args[0] == VISUDO:
            assert args[1:] == ["-c", "-f", STAGED]
            return self.visudo_rc
        if args[0] == "mv":
            assert args[1] == "-f" and args[2] == args[3] + ".new", cmd
            self.files[args[3]] = self.files.pop(args[2])
            self.modes[args[3]] = self.modes.pop(args[2])
            return 0
        if args[0] == "rm":
            self.files.pop(args[-1], None)
            return 0
        raise AssertionError(f"unexpected command: {cmd}")

    def read(self, sudo: list[str], path: Any) -> str | None:
        return self.files.get(str(path))

    def exists(self, sudo: list[str], path: Any) -> bool:
        return str(path) in self.files or str(path) in self.dirs

    def root_only(self, path: str) -> bool:
        return not any(path == w or path.startswith(w.rstrip("/") + "/") for w in self.writable)

    def wrapper(self, name: str) -> str | None:
        """The real check's answer: the program is in place and is what this agent writes."""
        path = WRAPPERS[name]
        expected = system_updater.wrapper_text(name)
        return path if expected is not None and self.files.get(path) == expected else None

    def programs(self) -> dict[str, str]:
        return {path: self.files[path] for path in WRAPPERS.values() if path in self.files}


def _programs() -> dict[str, str]:
    """The programs init writes on a host with apt-get, by path."""
    return {path: str(system_updater.wrapper_text(name)) for name, path in WRAPPERS.items()}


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
        monkeypatch.setattr(agent_main, "_exists_as_root", root.exists)
        monkeypatch.setattr(system_updater, "root_only", root.root_only)
        monkeypatch.setattr(system_updater, "wrapper", root.wrapper)
        return root

    return make


def _rule() -> str:
    rule = system_updater.sudo_rule("svc")
    assert rule is not None
    return rule


def test_init_installs_the_exact_rule(host: Any, capsys: pytest.CaptureFixture[str]) -> None:
    root = host()
    agent_main.cmd_init()
    assert root.files == {**_programs(), RULE_FILE: _rule()}
    out = capsys.readouterr().out
    assert f"Installed {RULE_FILE}" in out
    assert f"{FWUPDMGR} update -y --no-reboot-check" in out
    assert f"{SYSTEMCTL} reboot" in out
    assert f'{WRAPPERS["apt-update"]} ""' in out


def test_init_writes_the_apt_programs_before_the_rule_that_names_them(
    host: Any, capsys: pytest.CaptureFixture[str],
) -> None:
    root = host()
    agent_main.cmd_init()
    # Root's folders, made one by one, and root's programs, 0755: only root may change them.
    made = [cmd[5] for cmd in root.calls if cmd[1:3] == ["install", "-d"]]
    assert made == ["/opt/faden-agent", LIBEXEC]
    assert all(root.modes[path] == "0755" for path in WRAPPERS.values())
    assert root.modes[RULE_FILE] == "0440"
    moved = [cmd[4] for cmd in root.calls if cmd[1] == "mv"]
    assert moved == [*WRAPPERS.values(), RULE_FILE]
    assert all(f"Wrote {path}" in capsys.readouterr().out for path in [WRAPPERS["apt-update"]])


def test_init_leaves_the_programs_alone_when_they_are_current_and_rewrites_an_older_one(host: Any) -> None:
    programs = _programs()
    older = WRAPPERS["apt-upgrade"]
    root = host(
        {**programs, older: programs[older].replace("DEBIAN_FRONTEND=noninteractive", "X=1"), RULE_FILE: _rule()},
        dirs=HOST_DIRS | {"/opt/faden-agent", LIBEXEC},
    )
    agent_main.cmd_init()
    assert root.files == {**programs, RULE_FILE: _rule()}
    assert [cmd[4] for cmd in root.calls if cmd[1] == "mv"] == [older]


def test_init_keeps_no_program_where_others_than_root_may_change_a_folder(
    host: Any, capsys: pytest.CaptureFixture[str],
) -> None:
    root = host({RULE_FILE: WIDE}, writable=frozenset({"/opt"}))
    _init_fails()
    assert root.files == {RULE_FILE: WIDE}
    assert root.calls == []
    assert "may be changed by others than root" in capsys.readouterr().err


def test_a_program_changed_on_its_way_is_never_put_in_place(host: Any, capsys: pytest.CaptureFixture[str]) -> None:
    root = host({RULE_FILE: WIDE}, tamper=WRAPPERS["apt-update"] + ".new")
    _init_fails()
    assert root.files == {RULE_FILE: WIDE}
    assert f"Failed to write {WRAPPERS['apt-update']}" in capsys.readouterr().err


def test_a_host_without_apt_get_gets_no_programs(host: Any, tools: dict[str, str]) -> None:
    del tools["apt-get"]
    root = host()
    agent_main.cmd_init()
    assert root.programs() == {}
    assert not [cmd for cmd in root.calls if cmd[1:3] == ["install", "-d"]]
    assert root.files == {RULE_FILE: _rule()}


def test_an_agent_that_runs_as_root_gets_no_rule(
    host: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = host()
    monkeypatch.setattr(agent_main, "_resolve_service_user", lambda: ("root", "root", "/root"))
    agent_main.cmd_init()
    assert root.files == {}
    assert root.calls == []
    assert "needs no sudoers rule" in capsys.readouterr().out


def test_init_replaces_the_wider_rule_an_earlier_init_wrote(
    host: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    root = host({RULE_FILE: WIDE})
    agent_main.cmd_init()
    assert root.files == {**_programs(), RULE_FILE: _rule()}
    assert f"Replaced the wider rule in {RULE_FILE}" in capsys.readouterr().out


def test_init_leaves_an_up_to_date_rule_alone(host: Any, capsys: pytest.CaptureFixture[str]) -> None:
    root = host({**_programs(), RULE_FILE: _rule()}, dirs=HOST_DIRS | {"/opt/faden-agent", LIBEXEC})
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
    # The programs the printed rule names are in place; the file is not touched.
    assert root.files == {**_programs(), RULE_FILE: text}
    assert not [cmd for cmd in root.calls if RULE_FILE in cmd or STAGED in cmd]
    err = capsys.readouterr().err
    assert "left as it is" in err
    assert all(f"    {line}\n" in err for line in _rule().strip().splitlines())


def test_a_rule_that_fails_visudo_is_never_put_in_place(
    host: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    root = host({RULE_FILE: WIDE}, visudo_rc=1)
    _init_fails()
    assert root.files == {**_programs(), RULE_FILE: WIDE}
    assert "Failed to install" in capsys.readouterr().err


def test_a_rule_changed_on_its_way_is_never_put_in_place(
    host: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    root = host(tamper=STAGED)
    _init_fails()
    assert root.files == _programs()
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
    # env exists on every POSIX host, owned by root in a folder only root writes.
    env = system_updater.system_tool("env")
    assert env is not None
    assert env == os.path.realpath(env) and env.startswith("/")
