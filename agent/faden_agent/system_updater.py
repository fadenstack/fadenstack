"""Operating-system package and firmware updates on a Linux machine.

Profile-driven: *update_config* from the machine's profile picks the upgrade
(``upgrade`` or ``dist-upgrade``), whether firmware is checked through
``fwupdmgr``, and the reboot policy.

Two update scopes reach the console:

* **system** -- OS packages through apt-get, dnf or yum;
* **firmware** -- device firmware through ``fwupdmgr``.

Every step's exit code decides whether it worked. A step that fails ends the
command with a message that names the step (``result["error"]``); a machine
that cannot reach its package sources never reads "up to date". macOS and
Windows machines are refused: their updates are not managed here.

What runs as root runs through ``sudo -n`` and is, word for word, one of
``SUDO_COMMANDS``. ``faden-agent init`` lets the agent's user run exactly those
lines as root (ASVS 5.0 V13.2.2). apt-get runs through small programs that init
writes in ``WRAPPER_DIR``, one per apt action, which take no arguments. A line
sudo does not allow fails at once, with a message that says how to install the
rule, instead of waiting for a password.

An agent updated from an earlier release keeps the rule its earlier init
wrote until init runs again: apt and fwupdmgr with any arguments. The
fwupdmgr lines run under it as they are. Where sudo refuses an apt-get line
and allows the matching apt line of ``EARLIER_RULE_LINES``, that line runs
instead, as the earlier agent ran it, and the console is told to run init.
Those lines are never part of the rule init writes now.

Progress is streamed via the standard ``emit_progress`` callback.
"""

from __future__ import annotations

import asyncio
import logging
import os
import platform
import re
import shlex
import shutil
import sys
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

ProgressEmitter = Callable[[dict[str, Any]], Awaitable[None]]

#: Where the programs of SUDO_COMMANDS are looked up: the distribution's own
#: copies, never one found earlier on somebody's PATH.
SYSTEM_PATH = "/usr/sbin:/usr/bin:/sbin:/bin"
_PLAIN_PATH = re.compile(r"/[A-Za-z0-9._/+-]+")

#: The words of SUDO_COMMANDS and EARLIER_RULE_LINES that name a program; each runs by its real path.
_TOOLS = frozenset({"apt-get", "apt", "dnf", "yum", "fwupdmgr", "systemctl"})

#: Where `faden-agent init` writes the programs that run apt-get for system updates
#: (``wrapper_text``). /opt and the folders above it are root's alone on the distributions apt runs
#: on, where /usr/local may be writable by the staff group.
WRAPPER_DIR = "/opt/faden-agent/libexec"

# apt-get without questions: debconf takes its defaults, dpkg keeps a
# configuration file the administrator changed. sudo drops the environment, so
# each apt action is a program of its own that sets the environment and runs
# apt-get with fixed words (``wrapper_text``). The rule names it with "": no
# arguments, so none can be added or regrouped. It needs no env line either: on
# some systems env is one name of a multi-call binary, and sudo, which matches a
# rule by the program's file, would allow that file's other names too.
_APT_ASSUME = ("-q", "-y", "-o", "Dpkg::Options::=--force-confdef", "-o", "Dpkg::Options::=--force-confold")
#: Each apt action: the name of its program in WRAPPER_DIR, and the words it gives apt-get.
APT_ACTIONS: dict[str, tuple[str, ...]] = {
    "apt-update": ("-q", "update"),
    "apt-upgrade": (*_APT_ASSUME, "upgrade"),
    "apt-dist-upgrade": (*_APT_ASSUME, "dist-upgrade"),
}
#: apt-get's environment: the program init writes sets it, or the agent when it runs as root.
APT_ENV = {"PATH": SYSTEM_PATH, "LC_ALL": "C", "DEBIAN_FRONTEND": "noninteractive"}

APT_REFRESH = ("apt-update",)
APT_UPGRADE = ("apt-upgrade",)
APT_DIST_UPGRADE = ("apt-dist-upgrade",)
DNF_UPGRADE = ("dnf", "-y", "-q", "upgrade")
YUM_UPGRADE = ("yum", "-y", "-q", "upgrade")
FIRMWARE_REFRESH = ("fwupdmgr", "refresh", "--force")
FIRMWARE_LIST = ("fwupdmgr", "get-updates")
FIRMWARE_UPDATE = ("fwupdmgr", "update", "-y", "--no-reboot-check")
REBOOT = ("systemctl", "reboot")

#: Every command line this module runs as root, word for word. ``faden-agent
#: init`` lets the agent's user run exactly these through sudo, and nothing
#: else, so a call below that changes its words must change here too:
#: tests/test_sudo_rule.py compares the two.
SUDO_COMMANDS: tuple[tuple[str, ...], ...] = (
    APT_REFRESH,
    APT_UPGRADE,
    APT_DIST_UPGRADE,
    DNF_UPGRADE,
    YUM_UPGRADE,
    FIRMWARE_REFRESH,
    FIRMWARE_LIST,
    FIRMWARE_UPDATE,
    REBOOT,
)

# The rule an earlier `faden-agent init` wrote lets the agent's user run apt and fwupdmgr with any
# arguments, and nothing else. Under it, each apt action runs as the apt line below. sudo drops
# the environment and that rule allows nothing that sets it, so debconf may ask here: such a step
# waits until its timeout and fails. Running init again replaces the rule.
_EARLIER_APT = ("apt", "-q")
_EARLIER_APT_UPGRADE = (
    *_EARLIER_APT, "-y", "-o", "Dpkg::Options::=--force-confdef", "-o", "Dpkg::Options::=--force-confold",
)
EARLIER_RULE_LINES: dict[tuple[str, ...], tuple[str, ...]] = {
    APT_REFRESH: (*_EARLIER_APT, "update"),
    APT_UPGRADE: (*_EARLIER_APT_UPGRADE, "upgrade"),
    APT_DIST_UPGRADE: (*_EARLIER_APT_UPGRADE, "full-upgrade"),
}
EARLIER_RULE_NOTICE = (
    "This machine still has the sudo rule of an earlier agent, which lets the agent's user run apt with "
    "any arguments as root. System updates use it for now. Run `sudo faden-agent init` once on this "
    "machine: it replaces the rule with one for the exact commands system updates run."
)

#: What apt-get update prints for a source it could not read. It exits 0 on
#: these, so they count as a failure here (read with LC_ALL=C).
_APT_FETCH_FAILED = re.compile(
    r"^(?:Err:|E: |W: Failed to fetch|W: Some index files failed to download).*$", re.MULTILINE,
)
#: sudo refusing the line, as opposed to the program failing (sudo speaks the caller's LC_ALL=C).
_SUDO_REFUSED = re.compile(
    r"^(?:sudo(?:-rs)?: .*(?:password is required|authentication is required|terminal is required)"
    r"|Sorry, user .* is not allowed)",
    re.MULTILINE,
)

_REBOOT_MARKER = Path("/var/run/reboot-required")


class _StepFailed(Exception):
    """A step that did not work; the message is what the console shows."""

    def __init__(self, message: str, *, code: int = 1, output: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.output = output


def system_tool(name: str) -> str | None:
    """The distribution's copy of *name*, by its real path, when only root can change it."""
    found = shutil.which(name, path=SYSTEM_PATH)
    if not found:
        return None
    path = os.path.realpath(found)
    if not _PLAIN_PATH.fullmatch(path):
        return None
    try:
        for part in (path, os.path.dirname(path)):
            st = os.stat(part)
            if st.st_uid != 0 or st.st_mode & 0o022:
                return None
    except OSError:
        return None
    return path


def root_only(path: str) -> bool:
    """Whether only root can change *path* and every folder above it, with no link on the way."""
    if not _PLAIN_PATH.fullmatch(path) or os.path.realpath(path) != path:
        return False
    part = path
    try:
        while True:
            st = os.lstat(part)
            if st.st_uid != 0 or st.st_mode & 0o022:
                return False
            parent = os.path.dirname(part)
            if parent == part:
                return True
            part = parent
    except OSError:
        return False


def wrapper_text(name: str) -> str | None:
    """The program init writes for the apt action *name*, or None on a host without apt-get.

    It sets APT_ENV and runs apt-get with the action's words. It reads no argument; of the
    environment, it relies on sudo's env_reset (the default) for what it does not set.
    """
    apt_get = system_tool("apt-get")
    if apt_get is None:
        return None
    assignments = " ".join(f"{key}={value}" for key, value in APT_ENV.items())
    words = " ".join(shlex.quote(word) for word in (apt_get, *APT_ACTIONS[name]))
    return (
        "#!/bin/sh\n"
        "# Written by faden-agent init. System updates run this as root through sudo, without arguments.\n"
        f"export {assignments}\n"
        f"exec {words}\n"
    )


def wrapper(name: str) -> str | None:
    """The path of the program init wrote for the apt action *name*, or None (run init).

    None unless only root can change it and it is, to the byte, what this agent would write: an
    agent updated without init running again finds an older program or none.
    """
    path = f"{WRAPPER_DIR}/{name}"
    expected = wrapper_text(name)
    if expected is None or not root_only(path) or not os.access(path, os.X_OK):
        return None
    try:
        with open(path, encoding="utf-8", newline="") as f:
            text = f.read(len(expected) + 1)
    except (OSError, UnicodeDecodeError):
        return None
    return path if text == expected else None


def command_line(cmd: Sequence[str]) -> list[str] | None:
    """*cmd* with each program named by its path, or None when one of them is missing here."""
    line: list[str] = []
    for word in cmd:
        if word in APT_ACTIONS or word in _TOOLS:
            path = wrapper(word) if word in APT_ACTIONS else system_tool(word)
            if path is None:
                return None
            word = path
        line.append(word)
    return line


def _sudoers_word(word: str) -> str:
    """*word* as sudoers reads a command argument: these four characters need a backslash."""
    return re.sub(r"([\\,:=])", r"\\\1", word)


def sudo_rule(user: str) -> str | None:
    """The sudoers rule that lets *user* run this host's SUDO_COMMANDS as root, or None when none is needed.

    One entry per command line, arguments included: sudo refuses the same
    programs with any other arguments, and a program without arguments (the apt
    actions) with any at all (""). Only the lines whose programs this host has,
    and none at all on a host without a package or firmware tool. A first line
    sets secure_path for *user*, so what the programs start comes from
    SYSTEM_PATH, never from the caller's PATH. A user in sudo's exempt_group is
    exempt from secure_path; the apt programs set PATH themselves.
    """
    entries: list[str] = []
    for cmd in SUDO_COMMANDS:
        line = command_line(cmd)
        if line is None or (cmd is REBOOT and not entries):
            continue
        entry = " ".join(_sudoers_word(word) for word in line)
        if len(line) == 1:
            entry += ' ""'
        if entry not in entries:
            entries.append(entry)
    if not entries:
        return None
    return f'Defaults:{user} secure_path="{SYSTEM_PATH}"\n{user} ALL=(root) NOPASSWD: {", ".join(entries)}\n'


def _needs_sudo() -> bool:
    """Return True if the current process is not running as root."""
    return os.geteuid() != 0


def _on_linux() -> bool:
    return sys.platform == "linux"


def _detect_package_manager() -> str | None:
    """The package manager system updates run on this host."""
    for program, mgr in (("apt-get", "apt"), ("dnf", "dnf"), ("yum", "yum")):
        if shutil.which(program):
            return mgr
    return None


def _has_fwupdmgr() -> bool:
    return _on_linux() and shutil.which("fwupdmgr") is not None


def _reboot_required() -> bool:
    """Whether the system asks for a reboot (Debian and Ubuntu mark it with a file)."""
    return _REBOOT_MARKER.exists()


async def _run(cmd: list[str], *, timeout: int = 300, env: dict[str, str] | None = None) -> tuple[int, str]:
    """Run a subprocess and return (returncode, combined output); *env* is added to the agent's environment."""
    log.debug("Running: %s", " ".join(cmd))
    # LC_ALL=C: the parsers read English. sudo keeps LC_* when it is this plain.
    env = {**os.environ, "DCONF_PROFILE": "memory", "LC_ALL": "C", **(env or {})}
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            env=env,
        )
    except OSError as exc:
        return 127, f"{cmd[0]}: {exc.strerror or exc}"
    try:
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        log.warning("Command timed out: %s", " ".join(cmd))
        return -1, f"Timed out after {timeout} s"
    output = (stdout or b"").decode("utf-8", errors="replace")
    code = proc.returncode or 0
    if code != 0:
        log.warning("Command failed (exit %d): %s\n%s", code, " ".join(cmd), output[-1000:])
    return code, output


def _tail(output: str, lines: int = 3) -> str:
    """The last few lines of *output*, for a message the console shows."""
    kept = [line.strip() for line in output.strip().splitlines() if line.strip()][-lines:]
    text = " / ".join(kept)
    return f": {text[-300:]}" if text else ""


def _missing(cmd: Sequence[str]) -> str:
    """Why *cmd* cannot run here, for the console."""
    for word in cmd:
        if word in APT_ACTIONS and system_tool("apt-get") is not None:
            return (
                f"{WRAPPER_DIR}/{word} is missing, or not the program this agent runs. Run `sudo faden-agent "
                "init` on this machine: it writes the programs and the sudo rule that system updates use."
            )
        tool = "apt-get" if word in APT_ACTIONS else word
        if tool in _TOOLS and system_tool(tool) is None:
            return f"{tool} is not installed in {SYSTEM_PATH}, or not owned by root."
    return f"{cmd[0]} is not installed in {SYSTEM_PATH}, or not owned by root."


def _as_root_directly(cmd: tuple[str, ...]) -> tuple[list[str] | None, dict[str, str] | None]:
    """*cmd* for an agent that runs as root: an apt action as the apt-get line its program runs."""
    if cmd[0] in APT_ACTIONS:
        return command_line(("apt-get", *APT_ACTIONS[cmd[0]])), APT_ENV
    return command_line(cmd), None


async def _earlier_rule_line(cmd: tuple[str, ...]) -> list[str] | None:
    """The line of EARLIER_RULE_LINES for *cmd*, when sudo lets the agent's user run it (``sudo -l``: nothing runs)."""
    earlier = EARLIER_RULE_LINES.get(cmd)
    line = command_line(earlier) if earlier else None
    if line is None:
        return None
    code, _ = await _run(["sudo", "-n", "-l", *line], timeout=30)
    return line if code == 0 else None


async def _as_root(
    cmd: tuple[str, ...], what: str, *, timeout: int, ok: tuple[int, ...] = (0,),
    emit_progress: ProgressEmitter | None = None,
) -> tuple[int, str]:
    """Run *cmd*, one of SUDO_COMMANDS, as root; raise _StepFailed when it does not work.

    When sudo refuses *cmd* and allows its line of EARLIER_RULE_LINES, that line runs, and
    *emit_progress* (when given) tells the console to run init.
    """
    sudo = _needs_sudo()
    line, env = (command_line(cmd), None) if sudo else _as_root_directly(cmd)
    code, output, refused = 0, "", False
    if line is not None:
        if sudo:
            code, output = await _run(["sudo", "-n", *line], timeout=timeout)
        else:
            code, output = await _run(line, timeout=timeout, env=env)
        refused = sudo and code == 1 and bool(_SUDO_REFUSED.search(output))
    if line is None or refused:
        earlier = await _earlier_rule_line(cmd) if sudo else None
        if earlier is None and line is None:
            raise _StepFailed(f"{what} failed: {_missing(cmd)}")
        if earlier is None:
            raise _StepFailed(
                f"{what} failed: sudo does not let the agent's user run `{' '.join(line or ())}` without a "
                "password. Run `sudo faden-agent init` on this machine: it installs the rule for the commands "
                "system updates run.",
                code=code,
                output=output,
            )
        log.warning("The sudo rule of an earlier agent is in place; running %s", " ".join(earlier))
        if emit_progress is not None:
            await emit_progress({"phase": "sudo_rule", "message": EARLIER_RULE_NOTICE})
        code, output = await _run(["sudo", "-n", *earlier], timeout=timeout)
    if code not in ok:
        raise _StepFailed(f"{what} failed (exit {code}){_tail(output)}", code=code, output=output)
    return code, output


async def _plain(cmd: list[str], what: str, *, timeout: int, ok: tuple[int, ...] = (0,)) -> tuple[int, str]:
    """Run *cmd* as the agent's user; raise _StepFailed when it does not work."""
    code, output = await _run(cmd, timeout=timeout)
    if code not in ok:
        raise _StepFailed(f"{what} failed (exit {code}){_tail(output)}", code=code, output=output)
    return code, output


async def _refresh_apt(emit_progress: ProgressEmitter) -> None:
    """apt-get update, failing on a source it could not read as well as on its exit code."""
    await emit_progress({"phase": "check_updates", "message": "Refreshing the package lists…"})
    _, output = await _as_root(APT_REFRESH, "Refreshing the package lists", timeout=300, emit_progress=emit_progress)
    failed = _APT_FETCH_FAILED.findall(output)
    if failed:
        raise _StepFailed(
            f"Refreshing the package lists failed: {' / '.join(line.strip() for line in failed[:3])}",
            output=output,
        )


def _no_package_manager(mgr: str | None) -> str:
    if mgr:
        return f"System updates do not run the package manager '{mgr}' that this machine's profile names."
    return "No supported package manager (apt-get, dnf or yum) was found on this machine."


def _not_linux() -> str:
    return f"System updates are managed on Linux machines only; this machine runs {platform.system()}."


# ── parsers ─────────────────────────────────────────────────────


def _parse_apt_upgradable(output: str) -> list[dict[str, str]]:
    """Parse ``apt list --upgradable``.

    Example line::

        bind9-dnsutils/jammy-updates 1:9.18.28 amd64 [upgradable from: 1:9.18.24]
    """
    packages: list[dict[str, str]] = []
    for line in output.splitlines():
        if "/" not in line or "Listing" in line:
            continue
        name = line.split("/")[0].strip()
        parts = line.split()
        new_version = parts[1] if len(parts) >= 2 else ""
        m = re.search(r"\[upgradable from:\s*(.+?)\]", line)
        old_version = m.group(1).strip() if m else ""
        if name:
            packages.append({
                "name": name,
                "old_version": old_version,
                "new_version": new_version,
            })
    return packages


def _parse_dnf_check_update(output: str) -> list[dict[str, str]]:
    """Parse ``dnf check-update`` output."""
    packages: list[dict[str, str]] = []
    for line in output.splitlines():
        parts = line.split()
        if len(parts) >= 2 and "." in parts[0]:
            packages.append({
                "name": parts[0],
                "old_version": "",
                "new_version": parts[1],
            })
    return packages


def _parse_fwupd_updates(output: str) -> list[dict[str, str]]:
    """Parse ``fwupdmgr get-updates`` text output.

    Device blocks look like::

        BMC Firmware
          Device ID:       xxxx
          Current version: 1.2.3
          Update Version:  1.2.4
    """
    devices: list[dict[str, str]] = []
    current: dict[str, str] | None = None

    for line in output.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        # Device name = non-indented line without a colon key-value
        if not line.startswith((" ", "\t")) and ":" not in stripped:
            if current and current.get("name"):
                devices.append(current)
            current = {"name": stripped}
        elif current is not None:
            low = stripped.lower()
            if low.startswith("current version:"):
                current["current_version"] = stripped.split(":", 1)[1].strip()
            elif low.startswith("update version:"):
                current["update_version"] = stripped.split(":", 1)[1].strip()
            elif low.startswith("summary:"):
                current["summary"] = stripped.split(":", 1)[1].strip()

    if current and current.get("name"):
        devices.append(current)
    return devices


# ── check ───────────────────────────────────────────────────────


async def check_updates(
    emit_progress: ProgressEmitter,
    *,
    update_config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Check for available system packages **and** firmware updates.

    Returns two separate lists driven by the profile's *update_config*. When a
    step fails, ``result["error"]`` says which and why, and the lists are not
    to be read.
    """
    cfg = update_config or {}
    firmware_enabled = cfg.get("firmware_enabled", _has_fwupdmgr())

    mgr = cfg.get("package_manager", "auto")
    if mgr == "auto":
        mgr = _detect_package_manager()

    result: dict[str, Any] = {
        "package_manager": mgr,
        "os": platform.system(),
        "system_packages": {
            "updates_available": False,
            "package_count": 0,
            "packages": [],
        },
        "firmware": {
            "available": False,
            "updates_available": False,
            "device_count": 0,
            "devices": [],
        },
    }
    if not _on_linux():
        result["error"] = _not_linux()
        return result
    try:
        await _check_packages(emit_progress, mgr, result)
        if firmware_enabled and _has_fwupdmgr():
            await _check_firmware(emit_progress, result)
    except _StepFailed as exc:
        result["error"] = str(exc)
        await emit_progress({"phase": "check_updates", "message": str(exc)})
    return result


async def _check_packages(emit_progress: ProgressEmitter, mgr: str | None, result: dict[str, Any]) -> None:
    packages: list[dict[str, str]] = []
    if mgr == "apt":
        await _refresh_apt(emit_progress)
        _, output = await _plain(["apt", "list", "--upgradable"], "Listing the package updates", timeout=60)
        packages = _parse_apt_upgradable(output)
    elif mgr in ("dnf", "yum"):
        await emit_progress({"phase": "check_updates", "message": f"Checking for package updates via {mgr}…"})
        # check-update exits 100 when there are updates, 0 when there are none.
        code, output = await _plain(
            [mgr, "check-update", "-q"], f"{mgr} check-update", timeout=300, ok=(0, 100),
        )
        packages = _parse_dnf_check_update(output) if code == 100 else []
    else:
        raise _StepFailed(_no_package_manager(mgr))

    await emit_progress({
        "phase": "check_updates",
        "message": f"Found {len(packages)} system package update(s)",
    })
    result["system_packages"] = {
        "updates_available": len(packages) > 0,
        "package_count": len(packages),
        "packages": packages[:200],
    }


async def _check_firmware(emit_progress: ProgressEmitter, result: dict[str, Any]) -> None:
    await emit_progress({"phase": "check_firmware", "message": "Refreshing firmware metadata…"})
    # fwupdmgr exits 2 when there is nothing to do -- not an error.
    await _as_root(FIRMWARE_REFRESH, "Refreshing the firmware metadata", timeout=300, ok=(0, 2))

    await emit_progress({"phase": "check_firmware", "message": "Checking for firmware updates…"})
    code, output = await _as_root(FIRMWARE_LIST, "Checking for firmware updates", timeout=120, ok=(0, 2))
    devices = _parse_fwupd_updates(output) if code == 0 else []

    await emit_progress({
        "phase": "check_firmware",
        "message": f"Found {len(devices)} firmware update(s)",
    })
    result["firmware"] = {
        "available": True,
        "updates_available": len(devices) > 0,
        "device_count": len(devices),
        "devices": devices[:50],
    }


# ── apply ───────────────────────────────────────────────────────


async def apply_updates(
    emit_progress: ProgressEmitter,
    *,
    scope: str = "all",
    update_config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Apply pending updates.

    Parameters
    ----------
    scope:
        ``"all"`` – system packages + firmware (default);
        ``"system"`` – system packages only;
        ``"firmware"`` – firmware only.
    update_config:
        Profile's update_config dict.

    The first step that fails ends the run: ``result["error"]`` says which and
    why, and the machine is not rebooted.
    """
    cfg = update_config or {}
    upgrade_command = cfg.get("upgrade_command", "upgrade")
    reboot_policy = cfg.get("reboot_policy", "prompt")
    firmware_enabled = cfg.get("firmware_enabled", _has_fwupdmgr())

    mgr = cfg.get("package_manager", "auto")
    if mgr == "auto":
        mgr = _detect_package_manager()

    result: dict[str, Any] = {
        "package_manager": mgr,
        "scope": scope,
        "system_update": None,
        "firmware_update": None,
        "reboot_required": False,
        "reboot_policy": reboot_policy,
    }
    if not _on_linux():
        result["error"] = _not_linux()
        return result
    try:
        if scope in ("all", "system"):
            await _apply_packages(emit_progress, mgr, upgrade_command, result)
        if scope == "firmware" or (scope == "all" and firmware_enabled and _has_fwupdmgr()):
            await _apply_firmware(emit_progress, result)
        await _reboot_if_needed(emit_progress, reboot_policy, result)
    except _StepFailed as exc:
        result["error"] = str(exc)
        await emit_progress({"phase": "apply_updates", "message": str(exc)})
    return result


def _outcome(code: int, output: str) -> dict[str, Any]:
    return {"success": code == 0, "exit_code": code, "output_tail": output[-2000:] if output else ""}


async def _apply_packages(
    emit_progress: ProgressEmitter, mgr: str | None, upgrade_command: str, result: dict[str, Any],
) -> None:
    if mgr == "apt":
        upgrade = APT_DIST_UPGRADE if upgrade_command == "dist-upgrade" else APT_UPGRADE
        await _refresh_apt(emit_progress)
    elif mgr in ("dnf", "yum"):
        upgrade = DNF_UPGRADE if mgr == "dnf" else YUM_UPGRADE
    else:
        raise _StepFailed(_no_package_manager(mgr))

    await emit_progress({"phase": "apply_system", "message": f"Applying system updates via {mgr}…"})
    try:
        code, output = await _as_root(upgrade, "Installing the package updates", timeout=1800)
    except _StepFailed as exc:
        result["system_update"] = _outcome(exc.code or 1, exc.output)
        raise
    result["system_update"] = _outcome(code, output)
    await emit_progress({"phase": "apply_system", "message": "System packages updated"})


async def _apply_firmware(emit_progress: ProgressEmitter, result: dict[str, Any]) -> None:
    if not _has_fwupdmgr():
        raise _StepFailed("Firmware updates need fwupdmgr, which is not installed on this machine.")
    await emit_progress({"phase": "apply_firmware", "message": "Refreshing firmware metadata…"})
    await _as_root(FIRMWARE_REFRESH, "Refreshing the firmware metadata", timeout=300, ok=(0, 2))

    await emit_progress({"phase": "apply_firmware", "message": "Applying firmware updates…"})
    try:
        # fwupdmgr exits 2 when there is nothing to update.
        _, output = await _as_root(FIRMWARE_UPDATE, "Installing the firmware updates", timeout=900, ok=(0, 2))
    except _StepFailed as exc:
        result["firmware_update"] = _outcome(exc.code or 1, exc.output)
        raise
    result["firmware_update"] = _outcome(0, output)
    await emit_progress({"phase": "apply_firmware", "message": "Firmware updated"})


async def _reboot_if_needed(emit_progress: ProgressEmitter, reboot_policy: str, result: dict[str, Any]) -> None:
    """Reboot when the system asks for it and the policy says so; a reboot that fails is reported."""
    result["reboot_required"] = reboot_required = _reboot_required()
    if not reboot_required:
        return
    await emit_progress({"phase": "reboot", "message": "System requires a reboot to complete updates"})
    if reboot_policy != "if_required":
        return
    await emit_progress({"phase": "reboot", "message": "Rebooting system…"})
    await _as_root(REBOOT, "The updates are installed, but rebooting", timeout=60)
    result["rebooting"] = True
