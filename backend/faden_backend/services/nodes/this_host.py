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
from typing import Any

from faden_backend.settings import settings

#: In ``labels_json``, which only the server writes.
MARK = "this_host"
#: What a token made for this host starts with. The server keeps the hash of the whole token, so nobody
#: can put it in front of another one; the dot is in no other token (``random_secret`` has none).
TOKEN_PREFIX = "here."


def is_loopback(host: str | None) -> bool:
    """Whether *host*, a machine's recorded address, means the machine itself."""
    bare = (host or "").strip().strip("[]").lower()
    if bare == "localhost":
        return True
    try:
        return ipaddress.ip_address(bare).is_loopback
    except ValueError:
        return False


def is_reserved(host: str | None) -> bool:
    """Whether *host* is a name containers have for this server's own host: no machine may report it as its own.

    The API records addresses only (nginx sets the caller's); this holds should another way in ever pass a name.
    """
    bare = (host or "").strip().removeprefix("host=").strip().rstrip(".").lower()
    return bare in {"host.docker.internal", "gateway.docker.internal", settings.this_host_address.lower() or None}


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
