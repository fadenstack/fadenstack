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

import ipaddress
import re
import socket
import threading
import time
from typing import Any

from faden_backend.settings import settings

#: In ``labels_json``, which only the server writes.
MARK = "this_host"
#: What a token made for this host starts with. The server keeps the hash of the whole token, so nobody
#: can put it in front of another one; the dot is in no other token (``random_secret`` has none).
TOKEN_PREFIX = "here."
#: A host name as a machine may report one: RFC 1123 labels, and the underscore some machines' names have.
#: Nothing else: no port, no user, no path, since the name goes into the address the server dials.
_LABEL = r"[a-z0-9_](?:[a-z0-9_\-]{0,61}[a-z0-9_])?"
_NAME = re.compile(rf"(?=.{{1,253}}\Z){_LABEL}(?:\.{_LABEL})*\Z", re.IGNORECASE | re.ASCII)
#: An IPv6 zone: an interface's name or number, nothing a URL reads as more.
_ZONE = re.compile(r"[a-z0-9_.\-]{1,32}\Z", re.IGNORECASE | re.ASCII)
#: What containers may have for the host they run on, next to ``this_host_address``.
_DOCKER_NAMES = ("host.docker.internal", "gateway.docker.internal")
#: How long an answer of the resolver, or its failure, is kept: heartbeats must not wait on DNS each time.
_FOUND_SECONDS = 300.0
_FAILED_SECONDS = 60.0
_MOST_ANSWERS = 16
#: name -> (until when, its addresses, or ``None`` after a failure).
_answers: dict[str, tuple[float, frozenset[ipaddress.IPv4Address | ipaddress.IPv6Address] | None]] = {}
_answers_lock = threading.Lock()


def _address(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """*host* as an address in one form (``::ffff:127.0.0.1`` is 127.0.0.1), or ``None`` for anything else.

    The whole text is read, never a part of it (ASVS 5.0 V2.2.1): brackets only as one pair around an IPv6
    address, a zone (``fe80::1%eth0``) only on an IPv6 address and only an interface's name, since it names
    an interface and not another address. The forms the resolver also reads as IPv4 (``3232252414``,
    ``0xc0a841fe``, ``127.1``) count as the address it would dial.
    """
    bracketed = len(host) >= 2 and host.startswith("[") and host.endswith("]")
    text = host[1:-1] if bracketed else host
    if "[" in text or "]" in text:
        return None
    text, percent, zone = text.partition("%")
    if percent and not _ZONE.match(zone):
        return None
    try:
        address = ipaddress.ip_address(text)
    except ValueError:
        if bracketed or percent or not _NAME.fullmatch(text):
            return None
        try:
            address = ipaddress.IPv4Address(socket.inet_aton(text))
        except OSError:
            return None
    if (bracketed or percent) and address.version != 6:
        return None
    return getattr(address, "ipv4_mapped", None) or address


def well_formed(host: str | None) -> bool:
    """Whether *host* is an address or a host name and nothing more (ASVS 5.0 V2.2.1).

    Read as it is stored and dialled: no prefix taken away, only a name's one final dot allowed.
    """
    text = (host or "").strip()
    return _address(text) is not None or _NAME.fullmatch(text.removesuffix(".")) is not None


def _bare(host: str | None) -> str:
    return (host or "").strip().rstrip(".").lower()


def is_loopback(host: str | None) -> bool:
    """Whether *host*, a machine's recorded address, means the machine itself."""
    bare = (host or "").strip().lower()
    address = _address(bare)
    return bare == "localhost" or (address is not None and address.is_loopback)


def _addresses_of(name: str) -> frozenset[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    """What *name* stands for in this container; raises ``OSError`` when it stands for nothing.

    Both outcomes are kept for a while. A name that was known and now fails keeps its last addresses,
    so a resolver's bad moment does not open what was closed (ASVS 5.0 V8.3.1). Blocks: call it from a thread.
    """
    with _answers_lock:
        until, found = _answers.get(name, (0.0, None))
    if time.monotonic() >= until:
        try:
            entries = socket.getaddrinfo(name, None)
        except OSError:
            fresh = None
        else:
            addresses = (_address(str(entry[4][0])) for entry in entries)
            fresh = frozenset(address for address in addresses if address is not None)
        with _answers_lock:
            # A failure keeps what is known, also what another thread found while this one asked.
            found = fresh if fresh is not None else _answers.get(name, (0.0, found))[1]
            if name not in _answers and len(_answers) >= _MOST_ANSWERS:
                del _answers[next(iter(_answers))]
            seconds = _FAILED_SECONDS if fresh is None else _FOUND_SECONDS
            _answers[name] = (time.monotonic() + seconds, found)
    if found is None:
        raise OSError(f"{name} stands for no address here")
    return found


def is_reserved(host: str | None) -> bool:
    """Whether *host* is what containers have for this server's own host: no machine may report it as its own.

    By name, and on a server that has an address for its host also by the addresses behind that name and
    Docker's (ASVS 5.0 V8.3.1). What is no address or host name at all is refused too: it goes into the
    address the server dials. On such a server another machine joins with an address, never a name: what
    a name stands for can change between this check and the dial. Not the host's address in the LAN: a
    machine that serves models next to the server on Linux joins with that one. May wait on the resolver:
    from async code, call it in a thread.
    """
    if not (host or "").strip():
        return False  # nothing reported: nothing to dial
    if not well_formed(host):
        return True
    bare = _bare(host)
    own = settings.this_host_address.lower()
    if bare in {*_DOCKER_NAMES, own or None}:
        return True
    if not own or bare == "localhost":
        return False
    address = _address(bare)
    return address is None or address in _reserved_addresses(own)


def _reserved_addresses(own: str) -> frozenset[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    found: set[ipaddress.IPv4Address | ipaddress.IPv6Address] = set()
    for name in dict.fromkeys((own, *_DOCKER_NAMES)):
        try:
            found |= _addresses_of(name)
        except OSError:  # no such name here: nothing behind it to protect
            continue
    return frozenset(found)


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
