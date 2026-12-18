"""What an engine's processes listen on, and whether they may.

An engine serves on its own port on 127.0.0.1, and its libraries open a few
more listeners on loopback ports that the system picks (torch's gloo does
that, even for one process). The sandbox cannot say on which address or port a
process may listen, so the agent looks at the sockets itself, at the start and
every few seconds after (``NativeRuntimeManager._watcher``).

Allowed: a loopback address (127.0.0.0/8, ``::1``, or the IPv4 form of
either) together with a port that is the engine's own or in the range the
system picks from. Every TCP socket that is listening and every bound UDP
socket counts. Anything else, and any socket that cannot be read, is a reason
to stop the engine.
"""

from __future__ import annotations

import ipaddress
import socket
from collections.abc import Iterable
from dataclasses import dataclass

import psutil

from faden_agent.native import proc as procs

#: A listener is found within this many seconds (the watcher looks at least every half of it).
CHECK_INTERVAL_S = 5.0
#: The ports the system picks from when a program asks for port 0 (IANA dynamic range).
FIRST_PICKED_PORT = 49152
LAST_PICKED_PORT = 65535


@dataclass(frozen=True)
class Listener:
    pid: int
    kind: str  # "tcp" or "udp"
    address: str
    port: int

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


def port_allowed(port: int, own_port: int) -> bool:
    return port == own_port or FIRST_PICKED_PORT <= port <= LAST_PICKED_PORT


def listening(proc: psutil.Process) -> list[Listener]:
    """The listening TCP sockets and the bound UDP sockets of one process; raises :class:`Unreadable`."""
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
        if conn.type == socket.SOCK_STREAM and conn.status == psutil.CONN_LISTEN:
            kind = "tcp"
        elif conn.type == socket.SOCK_DGRAM:
            kind = "udp"
        else:
            continue
        found.append(Listener(proc.pid, kind, str(conn.laddr[0]), int(conn.laddr[1])))
    return found


def violation(processes: Iterable[psutil.Process], own_port: int) -> str | None:
    """Why the engine may not go on, or ``None``. Sockets that cannot be read count against it."""
    for proc in processes:
        try:
            found = listening(proc)
        except Unreadable as exc:
            return f"could not be checked: its sockets could not be read ({exc})"
        for item in found:
            if not is_loopback(item.address):
                return f"listened on {item} ({item.kind}), an address other than 127.0.0.1"
            if not port_allowed(item.port, own_port):
                return f"listened on {item} ({item.kind}), a port it may not use"
    return None
