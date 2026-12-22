"""A machine's default name in Fadenstack, without its host name.

A host name often carries a person's name: macOS puts the user's first name in
the local host name. A machine that joined under it showed that name in the
console, the logs and the audit entries, for as long as it stayed a member.

The default name is made from the machine's own id instead: ``mac-`` or
``machine-`` and twelve hex digits (48 bits: two machines rarely share one). The id is hashed with a key of this
application's own (as machine-id(5) asks), so the name is stable for the
machine and does not give its id away. An operator can still choose a name:
``FADEN_NODE_AGENT_AGENT_ID``, or ``faden-agent config --set AGENT_ID=<name>``
before the join.
"""

from __future__ import annotations

import hashlib
import re
import socket
import subprocess
import sys
import uuid
from pathlib import Path

#: The key the machine id is hashed with: names from other applications do not match.
_KEY = b"fadenstack-agent-id:"
_MACHINE_ID_FILES = (Path("/etc/machine-id"), Path("/var/lib/dbus/machine-id"))
_CONTAINER_MARKERS = (Path("/.dockerenv"), Path("/run/.containerenv"))
_IOREG = "/usr/sbin/ioreg"
_PLATFORM_UUID = re.compile(r'"IOPlatformUUID"\s*=\s*"([0-9A-Fa-f-]{36})"')


def _linux_machine_id() -> str | None:
    for path in _MACHINE_ID_FILES:
        try:
            found = path.read_text(encoding="ascii").strip()
        except (OSError, UnicodeDecodeError):
            continue
        if re.fullmatch(r"[0-9a-f]{32}", found):
            return found
    return None


def _mac_platform_uuid() -> str | None:
    try:
        out = subprocess.run(  # a fixed system binary, no input of ours
            [_IOREG, "-rd1", "-c", "IOPlatformExpertDevice"],
            capture_output=True, text=True, timeout=10, check=False,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    found = _PLATFORM_UUID.search(out or "")
    return found.group(1).lower() if found else None


def _windows_machine_guid() -> str | None:
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Cryptography") as key:
            value, _ = winreg.QueryValueEx(key, "MachineGuid")
    except (ImportError, OSError):
        return None
    return str(value).strip().lower() or None


def machine_id() -> str | None:
    """The operating system's id for this machine, or ``None`` when it has none to read."""
    if sys.platform == "darwin":
        return _mac_platform_uuid()
    if sys.platform == "win32":
        return _windows_machine_guid()
    return _linux_machine_id()


def _in_container() -> bool:
    return any(marker.exists() for marker in _CONTAINER_MARKERS)


def default_agent_id() -> str:
    """``mac-`` or ``machine-`` and twelve hex digits from the machine's id: no host name in it.

    In a container the image's machine id can be the same on every host, so the
    container's own host name (its id) goes into the hash too. A machine with no
    id to read takes its network card's (``uuid.getnode``).
    """
    raw = machine_id() or f"node:{uuid.getnode():012x}"
    if _in_container():
        raw = f"{raw}:{socket.gethostname()}"
    digest = hashlib.sha256(_KEY + raw.encode()).hexdigest()[:12]
    return f"{'mac' if sys.platform == 'darwin' else 'machine'}-{digest}"


def configured_or_default(value: str | None) -> str:
    """*value* when an operator set one; the default name otherwise."""
    return (value or "").strip() or default_agent_id()


__all__ = ["configured_or_default", "default_agent_id", "machine_id"]
