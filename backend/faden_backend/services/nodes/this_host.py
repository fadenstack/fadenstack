"""A machine that is this server's own host: the server's containers and the model on one computer.

Such a machine's agent reports a loopback address and lets only loopback in.
A container cannot use that address (there it means the container itself), and
the server and the model share the machine's memory. A machine under any other
address is left exactly as it is.
"""

from __future__ import annotations

import ipaddress
from typing import Any

from faden_backend.settings import settings


def is_this_host(host: str | None) -> bool:
    """Whether *host*, a machine's recorded address, is the one this server runs on."""
    bare = (host or "").strip().strip("[]").lower()
    if bare == "localhost":
        return True
    try:
        return ipaddress.ip_address(bare).is_loopback
    except ValueError:
        return False


def dial_host(host: str) -> str:
    """The address the server's containers reach the machine at *host* by."""
    if is_this_host(host) and settings.this_host_address:
        return settings.this_host_address
    return host


def model_budget_bytes(node: Any) -> int | None:
    """The most memory a model may take on *node*, or ``None`` when the server does not share it."""
    return settings.model_memory_bytes if is_this_host(getattr(node, "host", None)) else None
