"""The vLLM worker's macOS sandbox (``sandbox-exec``).

The worker runs as the agent's own account, so without a sandbox a hostile
model or a vLLM bug could read the agent's credential (``state.json``), its
env file and the model-TLS key. The profile allows everything Metal and MLX
need (``allow default``) and then takes away, by path:

- reading or writing anything in the agent's state directory and the
  Fadenstack library (``/Library/Fadenstack``: builds, env file), except
  the runtime and the model store (read) and the worker's own home and tmp
  (read/write); metadata stays visible so path lookups work;
- writing anywhere but its home, its tmp and ``/dev/null``; Metal therefore
  keeps no shader cache on disk for a worker, which compiles its shaders at
  each start;
- removing, renaming or replacing its home and its tmp themselves;
- signalling, inspecting or reading the arguments of any process outside
  its own sandbox (the agent runs as the same user);
- opening apps, sending Apple events and starting launchd jobs, because what
  runs that way is not in this sandbox;
- asking macOS for any service but those in ``SERVICES``, so for example
  neither the keychain nor the clipboard;
- the network: it connects to nothing but its own port on this machine and
  to Unix sockets in its own tmp (no other port, no other address, no UDP,
  no name lookup). It may listen on loopback ports, because the engine's
  libraries pick random ones; the sandbox cannot limit the address or the
  port it listens on, so the agent checks the engine's listeners (``listeners.py``).

The log is a file descriptor the agent opened, so it needs no path rule.
"""

from __future__ import annotations

import os
from collections.abc import Iterable
from pathlib import Path

SANDBOX_EXEC = "/usr/bin/sandbox-exec"

#: The macOS services a worker may ask: the compiler of Metal kernels, and the
#: look-ups of its account's cache folder, user and groups.
SERVICES = (
    '(xpc-service-name "com.apple.MTLCompilerService")',
    '(global-name "com.apple.bsd.dirhelper")',
    '(global-name "com.apple.system.opendirectoryd.libinfo")',
    '(global-name "com.apple.system.opendirectoryd.membership")',
)


def _q(path: str | os.PathLike[str]) -> str:
    return _quoted(os.path.realpath(path))


def _q_own(path: Path) -> str:
    """A folder the worker writes to: only its parent is resolved, so the rule is for this very path."""
    return _quoted(os.path.join(os.path.realpath(path.parent), path.name))


def _quoted(text: str) -> str:
    if any(ch in text for ch in '"\\\n\r\x00'):
        raise ValueError(f"path not allowed in a sandbox profile: {text!r}")
    return f'"{text}"'


def _port(port: object) -> int:
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        raise ValueError(f"port is not an integer from 1 to 65535: {port!r}")
    return port


def profile(
    *,
    denied: Iterable[Path],
    readable: Iterable[Path],
    writable: Iterable[Path],
    port: int,
    tmp: Path,
) -> str:
    """The rules for a worker that serves on *port* and keeps its Unix sockets in *tmp*."""
    denied, readable, writable = list(denied), list(readable), list(writable)
    port = _port(port)
    # The last matching rule wins: general rules first, the agent's state
    # denied after them, the worker's own paths inside it allowed last.
    lines = ["(version 1)", "(allow default)"]
    # Other processes -- the agent above all, which runs as the same user --
    # can be neither signalled, inspected (task ports, pid info) nor have
    # their arguments and environment read. The worker's own processes,
    # which inherit this sandbox, can.
    lines += [
        "(deny signal)",
        "(allow signal (target same-sandbox))",
        "(deny mach-priv-task-port)",
        "(deny process-info*)",
        "(allow process-info* (target same-sandbox))",
        '(deny sysctl-read (sysctl-name-prefix "kern.procargs"))',
    ]
    # A program that macOS starts or steers for the worker would not inherit
    # this sandbox: no opening apps, no Apple events, no launchd jobs.
    lines += ["(deny lsopen)", "(deny appleevent-send)", "(deny job-creation)"]
    lines += ["(deny mach-lookup)", f"(allow mach-lookup {' '.join(SERVICES)})"]
    lines.append("(deny file-write*)")
    lines.append('(allow file-write* (literal "/dev/null"))')
    for path in denied:
        lines.append(f"(deny file-read-data file-write* (subpath {_q(path)}))")
    for path in readable:
        lines.append(f"(allow file-read-data (subpath {_q(path)}))")
    for path in writable:
        lines.append(f"(allow file-read-data file-write* (subpath {_q_own(path)}))")
        lines.append(f"(deny file-write-create file-write-unlink (literal {_q_own(path)}))")
    sockets = _q_own(tmp)
    lines += [
        "(deny network*)",
        '(allow network-bind network-inbound (local ip "localhost:*"))',
        f'(allow network-outbound (remote ip "localhost:{port}"))',
        "(allow network-bind network-inbound network-outbound",
        f"       (local unix-socket (subpath {sockets})) (remote unix-socket (subpath {sockets})))",
    ]
    return "\n".join(lines) + "\n"


def available() -> bool:
    return os.access(SANDBOX_EXEC, os.X_OK)


def wrap(argv: list[str], profile_text: str) -> list[str]:
    """``sandbox-exec`` execs the command: the pid and the arguments from ``serve`` on stay."""
    return [SANDBOX_EXEC, "-p", profile_text, *argv]
