"""A machine that is this server's own host: the server's containers and the model on one computer.

Such a machine's agent reports a loopback address and lets only loopback in.
A container cannot use that address (there it means the container itself), and
the server and the model share the machine's memory.

What a machine reports does not make it this one: any machine may report
127.0.0.1, at the join or in a later heartbeat. The server marks it when it
joins with a token made for its own host (``faden deploy --local-node`` asks an
administrator's session for one), and every later join decides anew. A machine
without the mark, or under any other address, is left exactly as it is
(ASVS 5.0 V8.3.1). On a server whose containers have an address for its host, a
machine at loopback without the mark is refused at the join (``loopback_refused``).
"""

from __future__ import annotations

import ipaddress
import re
import socket
import struct
import threading
import time
from pathlib import Path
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
#: Docker Desktop's own range on a Mac: every address in it leads to the host or Docker's machine.
_DOCKER_DESKTOP_NET = ipaddress.IPv4Network("192.168.65.0/24")
#: The kernel's table of IPv4 routes (Linux).
_ROUTES = Path("/proc/net/route")
#: NAT64's well-known prefix (RFC 6052): the last 32 bits are an IPv4 address.
_NAT64 = ipaddress.IPv6Network("64:ff9b::/96")
#: How long an answer of the resolver, or its failure, is kept: heartbeats must not wait on DNS each time.
_FOUND_SECONDS = 300.0
_FAILED_SECONDS = 60.0
_MOST_ANSWERS = 16
#: name -> (until when, its addresses, or ``None`` after a failure).
_answers: dict[str, tuple[float, frozenset[ipaddress.IPv4Address | ipaddress.IPv6Address] | None]] = {}
_answers_lock = threading.Lock()


def _carried_ipv4(
    address: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    """The IPv4 address inside *address* (IPv4-mapped, IPv4-compatible, NAT64), else *address* itself."""
    if isinstance(address, ipaddress.IPv6Address):
        number = int(address)
        # ``::`` (0) and ``::1`` (1) are unspecified and loopback, not IPv4-compatible.
        if address.ipv4_mapped is not None or address in _NAT64 or (number > 1 and not number >> 32):
            return ipaddress.IPv4Address(number & 0xFFFFFFFF)
    return address


def _address(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """*host* as an address in one form (``::ffff:127.0.0.1`` is 127.0.0.1), or ``None`` for anything else.

    The other IPv6 forms that carry an IPv4 address count as that address too: IPv4-compatible
    (``::192.168.65.254``, but not ``::`` and ``::1``) and NAT64 (``64:ff9b::/96``).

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
    return _carried_ipv4(address)


def canonical_address(host: str) -> str | None:
    """*host* in the one form it is stored and dialled in (``10.1`` is ``10.0.0.1``), or ``None``.

    The raw text would reach the dial URL and the certificate's names (ASVS 5.0 V2.2.1).
    """
    address = _address(host)
    return None if address is None else str(address)


def is_address(host: str) -> bool:
    """Whether *host* is an address the server can dial as it is written, not a name (ASVS 5.0 V2.2.1)."""
    return _address(host) is not None


def well_formed(host: str | None) -> bool:
    """Whether *host* is an address or a host name and nothing more (ASVS 5.0 V2.2.1).

    Read as it is stored and dialled: no prefix or surrounding space taken away, only a name's one final
    dot allowed.
    """
    text = host or ""
    if text != text.strip():
        return False
    return _address(text) is not None or _NAME.fullmatch(text.removesuffix(".")) is not None


def _bare(host: str | None) -> str:
    return (host or "").strip().rstrip(".").lower()


def is_loopback(host: str | None) -> bool:
    """Whether *host*, a machine's recorded address, means the machine itself."""
    bare = (host or "").strip().lower().removesuffix(".")
    address = _address(bare)
    # 0.0.0.0 and :: mean the machine itself to whoever dials them, as loopback does.
    return bare == "localhost" or (address is not None and (address.is_loopback or address.is_unspecified))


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
    Docker's, the container's default gateway, and Docker Desktop's range where Docker's name is in it
    (ASVS 5.0 V8.3.1). What is no address or host name at all is refused too: it goes into the
    address the server dials. On such a server another machine joins with an address, never a name: what
    a name stands for can change between this check and the dial. Not the host's address in the LAN: a
    machine that serves models next to the server on Linux joins with that one. May wait on the resolver:
    from async code, call it in a thread.
    """
    if not host:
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


def _default_gateways() -> frozenset[ipaddress.IPv4Address]:
    """The gateways of this container's default routes: on a Docker network, the host.

    Empty where there is no table to read (not Linux) or it cannot be read.
    """
    try:
        lines = _ROUTES.read_text(encoding="ascii").splitlines()[1:]
    except (OSError, ValueError):
        return frozenset()
    gateways = set()
    for line in lines:
        fields = line.split()
        if len(fields) < 3 or fields[1] != "00000000":
            continue
        try:  # little-endian hex
            gateway = ipaddress.IPv4Address(struct.pack("<I", int(fields[2], 16)))
        except (ValueError, struct.error):
            continue
        if int(gateway):
            gateways.add(gateway)
    return frozenset(gateways)


def _reserved_addresses(own: str) -> frozenset[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    """The addresses that lead to this server's own host from a container (ASVS 5.0 V8.3.1)."""
    found: set[ipaddress.IPv4Address | ipaddress.IPv6Address] = set()
    for name in dict.fromkeys((own, *_DOCKER_NAMES)):
        try:
            found |= _addresses_of(name)
        except OSError:  # no such name here: nothing behind it to protect
            continue
    found |= _default_gateways()
    try:
        behind_docker = _addresses_of("host.docker.internal")
    except OSError:
        behind_docker = frozenset()
    if any(address in _DOCKER_DESKTOP_NET for address in behind_docker):
        found |= set(_DOCKER_DESKTOP_NET)
    return frozenset(found)


class HostRefusedError(PermissionError):
    """A host no machine may report as its own: final, unlike a full queue (HTTP 403, not 429)."""


#: What a machine refused by :func:`loopback_refused` is told.
LOOPBACK_REFUSED = (
    "The machine reports a loopback address, where this server's containers reach only themselves: no request "
    "would reach its models. If this server runs on that machine, add it there with `faden deploy --local-node`; "
    "else give its agent the machine's own address."
)


def loopback_refused(host: str | None, *, this_host: bool) -> bool:
    """Whether a machine that joins at *host* is refused: at loopback, without a token made for this host.

    Only on a server whose containers have an address for its host. There a container dials loopback as itself
    (:func:`dial_host` takes the host's address for a marked machine alone), while the machine reads as healthy and
    its models as serving. A server without that address reaches loopback as it is (ASVS 5.0 V8.3.1).
    """
    return not this_host and bool(settings.this_host_address) and is_loopback(host)


def marked(labels: dict[str, Any] | None, *, this_host: bool) -> dict[str, Any]:
    """*labels* with the mark set or taken away: a new dictionary, for the column to notice."""
    rest = {key: value for key, value in (labels or {}).items() if key != MARK}
    return {**rest, MARK: True} if this_host else rest


def is_this_host(node: Any) -> bool:
    """Whether *node* is the machine this server runs on: marked at its join, and at its own loopback."""
    labels = getattr(node, "labels_json", None) or {}
    return labels.get(MARK) is True and is_loopback(getattr(node, "host", None))


def moves_across_loopback(node: Any, host: str | None) -> bool:
    """Whether *host* would move a marked *node* between loopback and another address.

    The join decides whether the server reaches its own machine at loopback (``is_this_host``). A later
    heartbeat does not change that, either way. A machine that joined at its own address and then reports
    127.0.0.1 or 0.0.0.0 (its advertised address taken away, or found no more) would otherwise be dialled at
    this server's host and named so in its certificate. Joining again decides anew.
    """
    labels = getattr(node, "labels_json", None) or {}
    return labels.get(MARK) is True and is_loopback(host) != is_loopback(getattr(node, "host", None))


def dial_host(node: Any) -> str:
    """The address the server's containers reach *node* by."""
    if is_this_host(node) and settings.this_host_address:
        return settings.this_host_address
    return node.host


def in_url(host: str) -> str:
    """*host* as a URL carries it: an IPv6 address in brackets (RFC 3986 section 3.2.2), else as it is.

    Hosts are stored as addresses (canonical_address), so a machine on IPv6 has one without brackets.
    """
    bare = (host or "").strip()
    try:
        return f"[{bare}]" if ipaddress.ip_address(bare).version == 6 else bare
    except ValueError:
        return bare


def model_budget_bytes(node: Any) -> int | None:
    """The most memory a model may take on *node*, or ``None`` when the server does not share it."""
    return settings.model_memory_bytes if is_this_host(node) else None
