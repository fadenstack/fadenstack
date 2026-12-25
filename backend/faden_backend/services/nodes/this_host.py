"""A machine that is this server's own host: the server's containers and the model on one computer.

Such a machine's agent reports a loopback address and lets only loopback in.
A container cannot use that address (there it means the container itself), and
the server and the model share the machine's memory.

What a machine reports does not make it this one: any machine may report
127.0.0.1, at the join or in a later heartbeat. The server marks it when it
joins with a token made for its own host (``faden deploy --local-node`` asks an
administrator's session for one), and every later join decides anew. A machine
without the mark, or under any other address, is left exactly as it is
(ASVS 5.0 V8.3.1).
"""

from __future__ import annotations

import functools
import ipaddress
import socket
from typing import Any

from faden_backend.settings import settings

#: In ``labels_json``, which only the server writes.
MARK = "this_host"
#: What a token made for this host starts with. The server keeps the hash of the whole token, so nobody
#: can put it in front of another one; the dot is in no other token (``random_secret`` has none).
TOKEN_PREFIX = "here."


def _address(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """*host* as an address in one form (``::ffff:127.0.0.1`` is 127.0.0.1), or ``None`` for a name."""
    try:
        address = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return None
    return getattr(address, "ipv4_mapped", None) or address


def is_loopback(host: str | None) -> bool:
    """Whether *host*, a machine's recorded address, means the machine itself."""
    bare = (host or "").strip().lower()
    address = _address(bare)
    return bare == "localhost" or (address is not None and address.is_loopback)


@functools.lru_cache(maxsize=4)
def _addresses_of(name: str) -> frozenset[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    """What *name* stands for in this container; a failure raises ``OSError`` and is not remembered."""
    found = {_address(str(entry[4][0]).partition("%")[0]) for entry in socket.getaddrinfo(name, None)}
    return frozenset(address for address in found if address is not None)


def is_reserved(host: str | None) -> bool:
    """Whether *host* is what containers have for this server's own host: no machine may report it as its own.

    By name or by the address behind the name. Not the host's address in the LAN: a machine that serves models
    next to the server on Linux joins with that one.
    """
    bare = (host or "").strip().removeprefix("host=").strip().rstrip(".").lower()
    own = settings.this_host_address.lower()
    if bare in {"host.docker.internal", "gateway.docker.internal", own or None}:
        return True
    address = _address(bare)
    if address is None or not own:
        return False
    try:
        return address in _addresses_of(own)
    except OSError:  # no such name here: nothing to protect
        return False


def marked(labels: dict[str, Any] | None, *, this_host: bool) -> dict[str, Any]:
    """*labels* with the mark set or taken away: a new dictionary, for the column to notice."""
    rest = {key: value for key, value in (labels or {}).items() if key != MARK}
    return {**rest, MARK: True} if this_host else rest


def is_this_host(node: Any) -> bool:
    """Whether *node* is the machine this server runs on: marked at its join, and at its own loopback."""
    labels = getattr(node, "labels_json", None) or {}
    return labels.get(MARK) is True and is_loopback(getattr(node, "host", None))


def dial_host(node: Any) -> str:
    """The address the server's containers reach *node* by."""
    if is_this_host(node) and settings.this_host_address:
        return settings.this_host_address
    return node.host


def model_budget_bytes(node: Any) -> int | None:
    """The most memory a model may take on *node*, or ``None`` when the server does not share it."""
    return settings.model_memory_bytes if is_this_host(node) else None
