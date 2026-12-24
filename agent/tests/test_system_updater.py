"""System updates say what happened: a step that fails ends the command with a message, never "up to date".

Every step's exit code counts, and apt-get update's warnings about a source
it could not read count too, because it exits 0 on them. sudo runs with -n,
so a line the sudoers rule does not allow fails at once with a message that
says how to install the rule. A reboot that fails is reported, and macOS and
Windows machines are refused.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from faden_agent import system_updater
from faden_agent.dispatcher import CommandDispatcher
from faden_agent.event_buffer import EventBuffer
from faden_agent.policy_guard import PolicyGuard
from faden_agent.state_store import StateStore

LIBEXEC = "/opt/faden-agent/libexec"
TOOLS = {
    "apt-get": "/usr/bin/apt-get",
    "dnf": "/usr/bin/dnf",
    "yum": "/usr/bin/yum",
    "fwupdmgr": "/usr/bin/fwupdmgr",
    "systemctl": "/usr/bin/systemctl",
}

FETCH_FAILED = """Hit:1 http://archive.ubuntu.com/ubuntu jammy InRelease
Err:2 http://mirror.example/ubuntu jammy-updates InRelease
  Temporary failure resolving 'mirror.example'
W: Failed to fetch http://mirror.example/ubuntu/dists/jammy-updates/InRelease
W: Some index files failed to download. They have been ignored, or old ones used instead.
"""
LEGACY_KEY = "W: http://repo.example/dists/stable/InRelease: Key is stored in legacy trusted.gpg keyring\n"
UPGRADABLE = "Listing...\ncurl/jammy-updates 7.81.0-1ubuntu1.20 amd64 [upgradable from: 7.81.0-1ubuntu1.18]\n"


class Host:
    """A Linux machine whose commands answer as told, by the program or subcommand they run."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, manager: str = "apt", root: bool = False) -> None:
        self.answers: dict[str, tuple[int, str]] = {}
        self.ran: list[list[str]] = []
        self.envs: list[dict[str, str] | None] = []
        self.reboot_required = False
        monkeypatch.setattr(system_updater, "system_tool", TOOLS.get)
        # The programs init writes, in place where apt-get is.
        monkeypatch.setattr(
            system_updater, "wrapper",
            lambda name: f"{LIBEXEC}/{name}" if system_updater.system_tool("apt-get") else None,
        )
        monkeypatch.setattr(system_updater, "_run", self.run)
        monkeypatch.setattr(system_updater, "_on_linux", lambda: True)
        monkeypatch.setattr(system_updater, "_needs_sudo", lambda: not root)
        monkeypatch.setattr(system_updater, "_has_fwupdmgr", lambda: "fwupdmgr" in TOOLS)
        monkeypatch.setattr(system_updater, "_detect_package_manager", lambda: manager)
        monkeypatch.setattr(system_updater, "_reboot_required", lambda: self.reboot_required)

    async def run(self, cmd: list[str], *, timeout: int = 300, env: dict[str, str] | None = None) -> tuple[int, str]:
        self.ran.append(cmd)
        self.envs.append(env)
        for key, answer in self.answers.items():
            if key in " ".join(cmd):
                return answer
        return 0, ""

    def ran_any(self, word: str) -> bool:
        return any(word in " ".join(cmd) for cmd in self.ran)


async def _emit(_: dict[str, Any]) -> None:
    return None


def _check(**cfg: Any) -> dict[str, Any]:
    return asyncio.run(system_updater.check_updates(_emit, update_config=cfg or None))


def _apply(scope: str = "all", **cfg: Any) -> dict[str, Any]:
    return asyncio.run(system_updater.apply_updates(_emit, scope=scope, update_config=cfg or None))


# -- check ------------------------------------------------------------------------------


def test_a_check_lists_the_updates_it_found(monkeypatch: pytest.MonkeyPatch) -> None:
    host = Host(monkeypatch)
    host.answers["apt-update"] = (0, LEGACY_KEY)
    host.answers["apt list"] = (0, "WARNING: apt does not have a stable CLI interface.\n" + UPGRADABLE)
    result = _check(firmware_enabled=False)
    assert "error" not in result
    assert result["system_packages"]["package_count"] == 1
    refresh = host.ran[0]
    assert refresh[:2] == ["sudo", "-n"]
    assert refresh[2:] == system_updater.command_line(system_updater.APT_REFRESH)


def test_a_source_apt_could_not_read_fails_the_check_though_apt_get_exits_0(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    host = Host(monkeypatch)
    host.answers["apt-update"] = (0, FETCH_FAILED)
    result = _check(firmware_enabled=False)
    assert result["error"].startswith("Refreshing the package lists failed: Err:2 http://mirror.example")
    assert "Failed to fetch" in result["error"]
    assert result["system_packages"]["updates_available"] is False
    assert not host.ran_any("apt list")


def test_a_warning_about_a_key_is_not_a_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    host = Host(monkeypatch)
    host.answers["apt-update"] = (0, LEGACY_KEY)
    assert "error" not in _check(firmware_enabled=False)


def test_a_refresh_that_exits_nonzero_fails_the_check(monkeypatch: pytest.MonkeyPatch) -> None:
    host = Host(monkeypatch)
    host.answers["apt-update"] = (100, "E: Could not get lock /var/lib/apt/lists/lock\n")
    result = _check(firmware_enabled=False)
    assert result["error"] == (
        "Refreshing the package lists failed (exit 100): E: Could not get lock /var/lib/apt/lists/lock"
    )


@pytest.mark.parametrize(
    "refusal",
    [
        "sudo: a password is required\n",
        "sudo: a terminal is required to read the password; either use the -S option or configure an askpass helper\n",
        "Sorry, user svc is not allowed to execute '/opt/faden-agent/libexec/apt-update' as root on host.\n",
        "sudo-rs: interactive authentication is required\n",
    ],
)
def test_a_line_sudo_does_not_allow_fails_at_once_and_says_how_to_allow_it(
    monkeypatch: pytest.MonkeyPatch, refusal: str,
) -> None:
    host = Host(monkeypatch)
    host.answers["apt-update"] = (1, refusal)
    result = _check(firmware_enabled=False)
    assert result["error"].startswith(
        "Refreshing the package lists failed: sudo does not let the agent's user run "
        "`/opt/faden-agent/libexec/apt-update` without a password."
    )
    assert "Run `sudo faden-agent init` on this machine" in result["error"]
    assert len(host.ran) == 1


def test_a_program_failing_after_a_sudo_warning_is_the_program_failing(monkeypatch: pytest.MonkeyPatch) -> None:
    host = Host(monkeypatch)
    host.answers["fwupdmgr refresh"] = (1, "sudo: unable to resolve host node7\nFailed to connect to daemon\n")
    result = _check(firmware_enabled=True)
    assert result["error"] == (
        "Refreshing the firmware metadata failed (exit 1): sudo: unable to resolve host node7 / "
        "Failed to connect to daemon"
    )


def test_a_program_that_is_missing_fails_the_step(monkeypatch: pytest.MonkeyPatch) -> None:
    host = Host(monkeypatch)
    monkeypatch.setattr(system_updater, "system_tool", {**TOOLS, "apt-get": None}.get)
    result = _check(firmware_enabled=False)
    assert result["error"] == (
        "Refreshing the package lists failed: apt-get is not installed in /usr/sbin:/usr/bin:/sbin:/bin, "
        "or not owned by root."
    )
    assert host.ran == []


def test_an_apt_program_init_has_not_written_says_to_run_init(monkeypatch: pytest.MonkeyPatch) -> None:
    # An agent updated without init running again: the program is missing or an older one.
    host = Host(monkeypatch)
    monkeypatch.setattr(system_updater, "wrapper", lambda name: None)
    result = _check(firmware_enabled=False)
    assert result["error"] == (
        "Refreshing the package lists failed: /opt/faden-agent/libexec/apt-update is missing, or not the "
        "program this agent runs. Run `sudo faden-agent init` on this machine: it writes the programs and "
        "the sudo rule that system updates use."
    )
    assert host.ran == []


@pytest.mark.parametrize(
    ("code", "output", "count", "error"),
    [
        (100, "curl.x86_64  7.76.1-26.el9  baseos\n", 1, None),
        (0, "", 0, None),
        (1, "Error: Failed to download metadata for repo 'baseos'\n", 0, "dnf check-update failed (exit 1)"),
    ],
)
def test_dnf_check_update_counts_by_its_exit_code(
    monkeypatch: pytest.MonkeyPatch, code: int, output: str, count: int, error: str | None,
) -> None:
    host = Host(monkeypatch, manager="dnf")
    host.answers["check-update"] = (code, output)
    result = _check(firmware_enabled=False)
    assert result["system_packages"]["package_count"] == count
    assert (result.get("error") or "").startswith(error or "")
    assert bool(result.get("error")) is bool(error)


def test_a_firmware_refresh_that_fails_fails_the_check(monkeypatch: pytest.MonkeyPatch) -> None:
    host = Host(monkeypatch)
    host.answers["fwupdmgr refresh"] = (1, "Failed to download due to server limit\n")
    result = _check(firmware_enabled=True)
    assert result["error"] == (
        "Refreshing the firmware metadata failed (exit 1): Failed to download due to server limit"
    )


def test_no_firmware_update_is_exit_2_with_no_devices(monkeypatch: pytest.MonkeyPatch) -> None:
    host = Host(monkeypatch)
    host.answers["get-updates"] = (2, "No updatable devices\n")
    result = _check(firmware_enabled=True)
    assert "error" not in result
    assert result["firmware"] == {"available": True, "updates_available": False, "device_count": 0, "devices": []}


def test_a_machine_without_a_package_manager_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    Host(monkeypatch, manager="")
    monkeypatch.setattr(system_updater, "_detect_package_manager", lambda: None)
    result = _check(firmware_enabled=False)
    assert result["error"] == "No supported package manager (apt-get, dnf or yum) was found on this machine."


@pytest.mark.parametrize("name", ["Darwin", "Windows"])
def test_macos_and_windows_are_refused(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    host = Host(monkeypatch)
    monkeypatch.setattr(system_updater, "_on_linux", lambda: False)
    monkeypatch.setattr(system_updater.platform, "system", lambda: name)
    for result in (_check(), _apply()):
        assert result["error"] == f"System updates are managed on Linux machines only; this machine runs {name}."
    assert host.ran == []


def test_an_agent_that_runs_as_root_runs_the_lines_without_sudo(monkeypatch: pytest.MonkeyPatch) -> None:
    host = Host(monkeypatch, root=True)
    monkeypatch.setattr(system_updater, "wrapper", lambda name: None)  # needs no init
    assert "error" not in _check(firmware_enabled=False)
    assert host.ran[0] == ["/usr/bin/apt-get", "-q", "update"]
    assert host.envs[0] == {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C", "DEBIAN_FRONTEND": "noninteractive"}
    assert not host.ran_any("sudo")


# -- apply ------------------------------------------------------------------------------


def test_apply_does_not_upgrade_from_package_lists_it_could_not_refresh(monkeypatch: pytest.MonkeyPatch) -> None:
    host = Host(monkeypatch)
    host.reboot_required = True
    host.answers["apt-update"] = (0, FETCH_FAILED)
    result = _apply("system", reboot_policy="if_required")
    assert result["error"].startswith("Refreshing the package lists failed")
    assert not host.ran_any("upgrade")
    assert not host.ran_any("reboot")


def test_an_upgrade_that_fails_is_reported_and_does_not_reboot(monkeypatch: pytest.MonkeyPatch) -> None:
    host = Host(monkeypatch)
    host.reboot_required = True
    host.answers["dist-upgrade"] = (100, "E: Sub-process /usr/bin/dpkg returned an error code (1)\n")
    result = _apply("system", upgrade_command="dist-upgrade", reboot_policy="if_required")
    assert result["error"] == (
        "Installing the package updates failed (exit 100): E: Sub-process /usr/bin/dpkg returned an error code (1)"
    )
    assert result["system_update"]["success"] is False
    assert result["system_update"]["exit_code"] == 100
    assert not host.ran_any("reboot")


@pytest.mark.parametrize("root", [False, True])
def test_the_upgrade_never_asks(monkeypatch: pytest.MonkeyPatch, root: bool) -> None:
    host = Host(monkeypatch, root=root)
    assert "error" not in _apply("system", upgrade_command="upgrade")
    if not root:
        # The program init writes, without arguments; it sets what apt-get needs (test_sudo_rule.py).
        assert ["sudo", "-n", f"{LIBEXEC}/apt-upgrade"] in host.ran
        return
    upgrade = next(cmd for cmd in host.ran if cmd[-1] == "upgrade")
    env = host.envs[host.ran.index(upgrade)]
    assert upgrade[0] == "/usr/bin/apt-get" and env is not None and env["DEBIAN_FRONTEND"] == "noninteractive"
    assert "-y" in upgrade and "Dpkg::Options::=--force-confold" in upgrade


def test_a_reboot_that_fails_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    host = Host(monkeypatch)
    host.reboot_required = True
    host.answers["systemctl reboot"] = (1, "Failed to reboot system via logind: Access denied\n")
    result = _apply("system", reboot_policy="if_required")
    assert result["error"] == (
        "The updates are installed, but rebooting failed (exit 1): Failed to reboot system via logind: Access denied"
    )
    assert "rebooting" not in result
    assert result["system_update"]["success"] is True


def test_a_reboot_that_starts_is_reported_as_rebooting(monkeypatch: pytest.MonkeyPatch) -> None:
    host = Host(monkeypatch)
    host.reboot_required = True
    result = _apply("system", reboot_policy="if_required")
    assert result["rebooting"] is True
    assert host.ran[-1] == ["sudo", "-n", "/usr/bin/systemctl", "reboot"]


@pytest.mark.parametrize("policy", ["prompt", "never"])
def test_a_reboot_waits_unless_the_policy_says_so(monkeypatch: pytest.MonkeyPatch, policy: str) -> None:
    host = Host(monkeypatch)
    host.reboot_required = True
    result = _apply("system", reboot_policy=policy)
    assert result["reboot_required"] is True
    assert "rebooting" not in result
    assert not host.ran_any("reboot")


def test_firmware_switched_off_in_the_profile_is_left_out_of_all(monkeypatch: pytest.MonkeyPatch) -> None:
    host = Host(monkeypatch)
    assert "error" not in _apply("all", firmware_enabled=False)
    assert not host.ran_any("fwupdmgr")


def test_firmware_asked_for_without_fwupdmgr_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    host = Host(monkeypatch)
    monkeypatch.setattr(system_updater, "_has_fwupdmgr", lambda: False)
    result = _apply("firmware")
    assert result["error"] == "Firmware updates need fwupdmgr, which is not installed on this machine."
    assert host.ran == []


def test_a_program_that_cannot_start_answers_127() -> None:
    code, output = asyncio.run(system_updater._run(["faden-no-such-program-for-this-test"]))
    assert code == 127
    assert output.startswith("faden-no-such-program-for-this-test: ")


# -- the console's command ----------------------------------------------------------------


def test_a_check_that_failed_fails_its_command(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    host = Host(monkeypatch)
    host.answers["apt-update"] = (0, FETCH_FAILED)
    dispatcher = CommandDispatcher(
        state_store=StateStore(tmp_path / "state.json"),
        runtime_manager=MagicMock(),
        policy_guard=PolicyGuard(),
        events=EventBuffer(),
        on_refresh_inventory=MagicMock(),
    )
    result = asyncio.run(dispatcher.handle({"id": "c1", "command_type": "check_system_updates"}, AsyncMock()))
    assert result["success"] is False
    assert result["error_message"].startswith("Refreshing the package lists failed: Err:2")
