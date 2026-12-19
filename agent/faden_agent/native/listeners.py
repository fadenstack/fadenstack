"""What an engine's processes listen on, and whether they may.

An engine serves on its own port on 127.0.0.1, and its libraries open a few
more listeners on loopback ports that the system picks (torch's gloo does
that, even for one process). The sandbox cannot say on which address or port a
process may listen, so the agent looks at the sockets itself, at the start and
every few seconds after (``NativeRuntimeManager._watcher``).

Allowed: a loopback address (127.0.0.0/8, ``::1``, or the IPv4 form of
either) together with a port that is the engine's own or in the range the
system picks from. Every TCP socket that is listening and every bound UDP
socket counts. A TCP socket in any other state (connected, closing, or only
bound) is allowed on a loopback address, on any port, and is a reason to stop
the engine on any other address. Anything else, and any socket that cannot be
read, is a reason to stop the engine. At most 2 seconds pass between two looks.

Processes of the engine are found by the record (``proc.collect``). A helper
that left the engine's family (a new session, an environment without the
engine's marker) is in no record; when the agent runs as the Mac service
account, ``outside_families`` looks at every other process of that account as
well, and ``end_outside`` ends one that listens at all (loopback included) or has a connection off loopback. The
connections of macOS's own four per-user daemons (see ``SYSTEM_DAEMONS``, found
by exact program path) are not checked there; their listeners are. In a
development run as a normal user, neither is called (``runs_as_service_account``
is false): the account's processes there are the developer's own.
"""

from __future__ import annotations

import ipaddress
import os
import pwd
import socket
import sys
from collections.abc import Callable, Collection, Iterable
from dataclasses import dataclass

import psutil

from faden_agent.native import proc as procs

#: At most this many seconds pass between two looks (the loops look every half of it).
CHECK_INTERVAL_S = 2.0
#: The ports the system picks from when a program asks for port 0 (IANA dynamic range).
FIRST_PICKED_PORT = 49152
LAST_PICKED_PORT = 65535


@dataclass(frozen=True)
class Listener:
    pid: int
    kind: str  # "tcp" or "udp"
    address: str
    port: int
    connection: bool = False  # a TCP socket that is not listening (connected, closing, or only bound)

    def __str__(self) -> str:
        host = f"[{self.address}]" if ":" in self.address else self.address
        return f"{host}:{self.port}"


class Unreadable(Exception):
    """The sockets of a process that is still running could not be read."""


def is_loopback(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_loopback


def port_allowed(port: int, own_port: int | Collection[int]) -> bool:
    own = {own_port} if isinstance(own_port, int) else set(own_port)
    return port in own or FIRST_PICKED_PORT <= port <= LAST_PICKED_PORT


def listening(proc: psutil.Process) -> list[Listener]:
    """The listening TCP sockets, the bound UDP sockets, and every other TCP socket of one process; raises :class:`Unreadable`."""
    try:
        sockets = proc.net_connections(kind="inet")
    except psutil.NoSuchProcess:
        if not procs.alive(proc):
            return []  # it ended while we looked: nothing left to listen
        raise Unreadable(f"process {proc.pid} did not answer") from None
    except (psutil.Error, OSError) as exc:
        raise Unreadable(f"process {proc.pid}: {type(exc).__name__}") from exc
    found = []
    for conn in sockets:
        if not conn.laddr:
            continue
        if conn.type == socket.SOCK_STREAM:
            kind, connection = "tcp", conn.status != psutil.CONN_LISTEN
        elif conn.type == socket.SOCK_DGRAM:
            kind, connection = "udp", False
        else:
            continue
        found.append(Listener(proc.pid, kind, str(conn.laddr[0]), int(conn.laddr[1]), connection))
    return found


def violation(processes: Iterable[psutil.Process], own_port: int | Collection[int]) -> str | None:
    """Why the engine may not go on, or ``None``. Sockets that cannot be read count against it."""
    for proc in processes:
        try:
            found = listening(proc)
        except Unreadable as exc:
            return f"could not be checked: its sockets could not be read ({exc})"
        for item in found:
            if not is_loopback(item.address):
                return f"{'had a connection' if item.connection else 'listened'} on {item} ({item.kind}), an address other than 127.0.0.1"
            if item.connection:
                continue  # connections on loopback are fine, on any port
            if not port_allowed(item.port, own_port):
                return f"listened on {item} ({item.kind}), a port it may not use"
    return None


# ── every other process of the service account ────────────────────


def runs_as_service_account() -> bool:
    """Whether the agent runs as the Mac service account (not in a development run)."""
    if sys.platform != "darwin":
        return False
    from faden_agent.darwin_service import SERVICE_USER  # noqa: PLC0415

    try:
        return pwd.getpwuid(os.getuid()).pw_name == SERVICE_USER
    except KeyError:
        return False


@dataclass(frozen=True)
class Outside:
    """A process of the account that is in no engine's family, with a listener or a connection it may not have, or sockets that cannot be read."""

    pid: int
    created: float
    name: str
    exe: str
    kind: str = ""  # "tcp" or "udp"; empty when the sockets could not be read
    address: str = ""
    port: int = 0
    connection: bool = False
    unreadable: str = ""  # why, when the sockets could not be read

    @property
    def where(self) -> str:
        host = f"[{self.address}]" if ":" in self.address else self.address
        return f"{host}:{self.port}"

    def describe(self) -> str:
        who = f"process {self.pid} ({self.name}, {self.exe})"
        if self.unreadable:
            return f"{who}, whose sockets could not be read ({self.unreadable})"
        why = "an address other than 127.0.0.1" if not is_loopback(self.address) else "a listener, which no process outside the engines may have"
        return f"{who} {'had a connection' if self.connection else 'listened'} on {self.where} ({self.kind}), {why}"


def _text(call: Callable[[], str]) -> str:
    try:
        return call() or "unknown"
    except (psutil.Error, OSError):
        return "unknown"


#: The four macOS daemons that run for the account whatever else is going on; found by their exact program path
#: (the kernel's path of the running program, never a name or an argument list).
SYSTEM_DAEMONS = frozenset({"/usr/sbin/distnoted", "/usr/libexec/lsd", "/usr/sbin/cfprefsd", "/usr/libexec/secd"})


def _outside_entry(proc: psutil.Process, own_ports: Collection[int]) -> Outside | None:
    """What one process outside every family does wrong, or ``None``; the process is already known to be one to look at."""
    created = proc.create_time()
    name, exe = _text(proc.name), _text(proc.exe)
    daemon = exe in SYSTEM_DAEMONS  # "unknown" (path not readable) is never one
    try:
        sockets = listening(proc)
    except Unreadable as exc:
        return Outside(proc.pid, created, name, exe, unreadable=str(exc))
    for item in sockets:
        if item.connection and (daemon or is_loopback(item.address)):
            continue  # a connection is fine on loopback, and any connection of the four daemons is
        return Outside(proc.pid, created, name, exe, item.kind, item.address, item.port, item.connection)
    return None


def outside_families(
    uid: int,
    families: Collection[int],
    own_ports: Collection[int],
    *,
    processes: Callable[[], Iterable[psutil.Process]] = psutil.process_iter,
    own_group: int | None = None,
    me: int | None = None,
    pgid: Callable[[int], int | None] = procs._pgid,  # noqa: SLF001
) -> list[Outside]:
    """Every process of *uid* outside the engines' *families* (pids) and the agent's own group that has a socket it may not.

    Read-only: it sends no signal. A process whose sockets cannot be read is listed too.

    A process outside every engine's family may listen nowhere, loopback included: a listening TCP socket or a
    bound UDP socket is listed whatever its address and port. A connection that is not listening is listed only
    off loopback. (*own_ports* is no longer a reason to allow a listener here; the engines' own families keep the
    rule of ``violation``.)

    The connections of the four macOS daemons (``SYSTEM_DAEMONS``) are not checked: they are macOS's own per-user
    daemons, they run outside the engine's sandbox, and their programs sit at system paths that the system protects,
    so a connection of theirs is ordinary. A daemon is told by the exact path of its running program
    (``Process.exe()``); the same name or argument list at another path is an ordinary process. The listeners of the
    daemons are checked like any other, and so are sockets of a daemon that cannot be read.
    """
    own_group = os.getpgrp() if own_group is None else own_group
    me = os.getpid() if me is None else me
    found: list[Outside] = []
    for proc in processes():
        try:
            if proc.pid <= 1 or proc.pid == me or proc.pid in families or proc.uids().real != uid:
                continue
            if pgid(proc.pid) == own_group:
                continue
            proc.create_time()
        except (psutil.Error, OSError):
            continue
        if not procs.alive(proc):
            continue
        try:
            entry = _outside_entry(proc, own_ports)
        except (psutil.Error, OSError):
            continue
        if entry is not None:
            found.append(entry)
    return found


def outside_again(
    entry: Outside,
    uid: int,
    families: Collection[int],
    own_ports: Collection[int],
    *,
    lookup: Callable[[int], psutil.Process] = psutil.Process,
    own_group: int | None = None,
    me: int | None = None,
    pgid: Callable[[int], int | None] = procs._pgid,  # noqa: SLF001
) -> list[Outside]:
    """Look at the one process *entry* names once more: what it does wrong now (nothing when it is gone or another process)."""
    try:
        proc = lookup(entry.pid)
        if abs(proc.create_time() - entry.created) > procs.FAMILY_TOLERANCE_S:
            return []
    except (psutil.NoSuchProcess, psutil.ZombieProcess):
        return []
    except (psutil.Error, OSError):
        return [entry]  # not known to be gone
    return outside_families(uid, families, own_ports, processes=lambda: [proc], own_group=own_group, me=me, pgid=pgid)


def others_alive(
    uid: int,
    *,
    processes: Callable[[], Iterable[psutil.Process]] = psutil.process_iter,
    own_group: int | None = None,
    me: int | None = None,
    pgid: Callable[[int], int | None] = procs._pgid,  # noqa: SLF001
) -> bool:
    """Whether a process of *uid* is alive outside the agent's own group and outside the four daemons.

    Read-only. A process whose program path cannot be read counts; so does one named like a daemon at another path.
    """
    own_group = os.getpgrp() if own_group is None else own_group
    me = os.getpid() if me is None else me
    for proc in processes():
        try:
            if proc.pid <= 1 or proc.pid == me or proc.uids().real != uid or pgid(proc.pid) == own_group:
                continue
        except (psutil.Error, OSError):
            continue
        if not procs.alive(proc):
            continue
        try:
            if proc.exe() in SYSTEM_DAEMONS:
                continue
        except (psutil.Error, OSError):
            pass
        return True
    return False


def end_outside(
    entry: Outside,
    uid: int,
    *,
    lookup: Callable[[int], psutil.Process] = psutil.Process,
    kill: Callable[[psutil.Process], None] = lambda proc: proc.kill(),
    own_group: int | None = None,
    me: int | None = None,
    pgid: Callable[[int], int | None] = procs._pgid,  # noqa: SLF001
) -> str:
    """SIGKILL the process *entry* names, only if it is still that process; returns what happened.

    Not sent for sockets that could not be read, for pid 1 or below, the agent itself or its group, a pid that
    now has another creation time, or another user.
    """
    own_group = os.getpgrp() if own_group is None else own_group
    me = os.getpid() if me is None else me
    if entry.unreadable:
        return "not sent: its sockets could not be read, so it is not known to listen"
    if entry.pid <= 1 or entry.pid == me:
        return "not sent: not a process to end"
    try:
        proc = lookup(entry.pid)
        if abs(proc.create_time() - entry.created) > procs.FAMILY_TOLERANCE_S:
            return "not sent: the pid now belongs to another process"
        if proc.uids().real != uid:
            return "not sent: it belongs to another user"
        if pgid(entry.pid) == own_group:
            return "not sent: it is in the agent's own process group"
        kill(proc)
    except psutil.NoSuchProcess:
        return "not sent: already gone"
    except (psutil.Error, OSError) as exc:
        return f"failed: {type(exc).__name__}"
    return "sent"


def still_running(entry: Outside, *, lookup: Callable[[int], psutil.Process] = psutil.Process) -> bool:
    try:
        proc = lookup(entry.pid)
        return abs(proc.create_time() - entry.created) <= procs.FAMILY_TOLERANCE_S and procs.alive(proc)
    except psutil.NoSuchProcess:
        return False
    except (psutil.Error, OSError):
        return True  # not known to be gone
