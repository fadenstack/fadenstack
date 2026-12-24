"""System updates keep working on a machine whose agent was updated without running init again.

An earlier `faden-agent init` wrote a rule that lets the agent's user run apt and fwupdmgr with any
arguments, and nothing else. These tests run the real updater against a sudo that reads that rule's
text, and against the rule init writes now: under the earlier rule the apt-get lines run as the
earlier agent's apt lines and the console is told to run init; under the current rule the exact
lines run and the earlier lines never do. Running init again narrows the rule (ASVS 5.0 V13.2.2).
"""

from __future__ import annotations

import asyncio
import re
from typing import Any

import pytest

from faden_agent import __main__ as agent_main
from faden_agent import system_updater

APT = "/usr/bin/apt"
FWUPDMGR = "/usr/bin/fwupdmgr"
LIBEXEC = "/opt/faden-agent/libexec"
TOOLS = {
    "apt-get": "/usr/bin/apt-get",
    "apt": APT,
    "dnf": "/usr/bin/dnf",
    "yum": "/usr/bin/yum",
    "fwupdmgr": FWUPDMGR,
    "systemctl": "/usr/bin/systemctl",
}
#: The rule as the earlier init wrote it: f"{user} ALL=(ALL) NOPASSWD: {cmds}\n", cmds being the
#: paths of apt and fwupdmgr that the host had.
EARLIER_RULE = f"svc ALL=(ALL) NOPASSWD: {APT}, {FWUPDMGR}\n"
UPGRADABLE = "Listing...\ncurl/jammy-updates 7.81.0-1ubuntu1.20 amd64 [upgradable from: 7.81.0-1ubuntu1.18]\n"


class Sudo:
    """``sudo -n`` reading one sudoers rule: a program alone allows any arguments, a program with
    arguments allows exactly those, a program with "" none. A line it does not allow is refused
    without running."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, rule: str | None, *, manager: str = "apt") -> None:
        self.entries: list[tuple[str, ...]] = []
        if rule:
            _, _, commands = rule.partition(" NOPASSWD: ")
            for entry in re.split(r"(?<!\\), ", commands.strip()):
                self.entries.append(tuple(re.sub(r"\\(.)", r"\1", w) for w in re.split(r"(?<!\\) ", entry)))
        self.as_root: list[tuple[str, ...]] = []
        self.listed: list[tuple[str, ...]] = []
        self.progress: list[str] = []
        self.reboot_required = False
        monkeypatch.setattr(system_updater, "system_tool", TOOLS.get)
        # The programs the current init writes are in place; under the earlier rule sudo refuses them.
        monkeypatch.setattr(system_updater, "wrapper", lambda name: f"{LIBEXEC}/{name}")
        monkeypatch.setattr(system_updater, "_run", self.run)
        monkeypatch.setattr(system_updater, "_on_linux", lambda: True)
        monkeypatch.setattr(system_updater, "_needs_sudo", lambda: True)
        monkeypatch.setattr(system_updater, "_has_fwupdmgr", lambda: True)
        monkeypatch.setattr(system_updater, "_detect_package_manager", lambda: manager)
        monkeypatch.setattr(system_updater, "_reboot_required", lambda: self.reboot_required)

    def allows(self, line: tuple[str, ...]) -> bool:
        return any(
            entry[0] == line[0] and (len(entry) == 1 or entry == line or entry[1:] == ('""',) and len(line) == 1)
            for entry in self.entries
        )

    async def run(self, cmd: list[str], *, timeout: int = 300, env: dict[str, str] | None = None) -> tuple[int, str]:
        if cmd[0] != "sudo":
            return 0, UPGRADABLE if cmd[:2] == ["apt", "list"] else ""
        assert cmd[1] == "-n", "never waits for a password"
        if cmd[2] == "-l":
            line = tuple(cmd[3:])
            self.listed.append(line)
            return (0, " ".join(line) + "\n") if self.allows(line) else (1, "")
        line = tuple(cmd[2:])
        if not self.allows(line):
            return 1, "sudo: a password is required\n"
        self.as_root.append(line)
        return 0, ""

    async def emit(self, event: dict[str, Any]) -> None:
        self.progress.append(event["message"])

    def check(self) -> dict[str, Any]:
        return asyncio.run(system_updater.check_updates(self.emit))

    def apply(self, scope: str = "all", **cfg: Any) -> dict[str, Any]:
        return asyncio.run(system_updater.apply_updates(self.emit, scope=scope, update_config=cfg or None))


def _exact(cmd: tuple[str, ...]) -> tuple[str, ...]:
    line = system_updater.command_line(cmd)
    assert line is not None
    return tuple(line)


def test_the_text_is_the_rule_init_replaces() -> None:
    assert agent_main._is_wide_rule(EARLIER_RULE, "svc")


@pytest.mark.parametrize(("upgrade_command", "apt_upgrade"), [("upgrade", "upgrade"), ("dist-upgrade", "full-upgrade")])
def test_under_the_earlier_rule_checking_and_installing_work(
    monkeypatch: pytest.MonkeyPatch, upgrade_command: str, apt_upgrade: str,
) -> None:
    sudo = Sudo(monkeypatch, EARLIER_RULE)
    checked = sudo.check()
    assert "error" not in checked, checked
    assert checked["system_packages"]["package_count"] == 1

    sudo.as_root.clear()
    result = sudo.apply("all", upgrade_command=upgrade_command)
    assert "error" not in result, result
    assert result["system_update"]["success"] is True
    assert result["firmware_update"]["success"] is True
    upgrade = (APT, "-q", "-y", "-o", "Dpkg::Options::=--force-confdef", "-o", "Dpkg::Options::=--force-confold",
               apt_upgrade)
    assert sudo.as_root == [
        (APT, "-q", "update"),
        upgrade,
        _exact(system_updater.FIRMWARE_REFRESH),
        _exact(system_updater.FIRMWARE_UPDATE),
    ]
    assert system_updater.EARLIER_RULE_NOTICE in sudo.progress


def test_under_the_earlier_rule_a_reboot_says_to_run_init(monkeypatch: pytest.MonkeyPatch) -> None:
    sudo = Sudo(monkeypatch, EARLIER_RULE)
    sudo.reboot_required = True
    result = sudo.apply("system", reboot_policy="if_required")
    assert result["system_update"]["success"] is True
    assert result["error"].startswith("The updates are installed, but rebooting failed: sudo does not let")
    assert "Run `sudo faden-agent init` on this machine" in result["error"]
    assert "rebooting" not in result


def test_under_the_earlier_rule_with_apt_alone_firmware_says_to_run_init(monkeypatch: pytest.MonkeyPatch) -> None:
    sudo = Sudo(monkeypatch, f"svc ALL=(ALL) NOPASSWD: {APT}\n")
    assert "error" not in sudo.apply("system")
    firmware = sudo.apply("firmware")
    assert "Run `sudo faden-agent init`" in firmware["error"]


def test_under_the_earlier_rule_dnf_says_to_run_init(monkeypatch: pytest.MonkeyPatch) -> None:
    # The earlier rule never allowed dnf or yum.
    sudo = Sudo(monkeypatch, EARLIER_RULE, manager="dnf")
    result = sudo.apply("system")
    assert "Run `sudo faden-agent init`" in result["error"]
    assert sudo.as_root == []


def test_under_the_earlier_rule_apt_works_before_init_wrote_the_programs(monkeypatch: pytest.MonkeyPatch) -> None:
    sudo = Sudo(monkeypatch, EARLIER_RULE)
    monkeypatch.setattr(system_updater, "wrapper", lambda name: None)
    result = sudo.apply("system")
    assert "error" not in result, result
    assert sudo.as_root[0] == (APT, "-q", "update")
    assert system_updater.EARLIER_RULE_NOTICE in sudo.progress


def test_under_the_rule_init_writes_now_the_exact_lines_run(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(system_updater, "system_tool", TOOLS.get)
    monkeypatch.setattr(system_updater, "wrapper", lambda name: f"{LIBEXEC}/{name}")
    rule = system_updater.sudo_rule("svc")
    assert rule is not None
    assert APT + " " not in rule and not rule.rstrip().endswith(APT), "the earlier lines are never in the rule"
    assert f'{LIBEXEC}/apt-update ""' in rule
    sudo = Sudo(monkeypatch, rule)
    sudo.reboot_required = True
    result = sudo.apply("all", upgrade_command="dist-upgrade", reboot_policy="if_required")
    assert "error" not in result, result
    assert result["rebooting"] is True
    assert sudo.as_root == [
        _exact(system_updater.APT_REFRESH),
        _exact(system_updater.APT_DIST_UPGRADE),
        _exact(system_updater.FIRMWARE_REFRESH),
        _exact(system_updater.FIRMWARE_UPDATE),
        _exact(system_updater.REBOOT),
    ]
    assert sudo.listed == [], "nothing asks sudo about the earlier lines"
    assert system_updater.EARLIER_RULE_NOTICE not in sudo.progress


def test_without_a_rule_nothing_runs_as_root(monkeypatch: pytest.MonkeyPatch) -> None:
    sudo = Sudo(monkeypatch, None)
    result = sudo.apply("all")
    assert "Run `sudo faden-agent init` on this machine" in result["error"]
    assert sudo.as_root == []
