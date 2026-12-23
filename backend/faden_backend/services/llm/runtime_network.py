"""A runtime on this server's Docker joins a network of its own, so the gateway reaches it by name.

A Local Docker runtime publishes its engine's port on 127.0.0.1 only (``port_bind.py``): the engine asks
no credential of a caller. In a Compose install the gateway, the backend and its worker run in containers of
their own, where 127.0.0.1 is their own loopback. That address reached nothing there, and no chat got an
answer.

So the runtime's container also joins :attr:`Settings.runtime_network` (Compose: ``faden-runtimes``) under
the alias :func:`alias`, and its address there is :func:`address`. Compose makes that network ``internal``
and puts only the gateway, the backend and its worker on it besides the runtimes: of the services, only those
reach the engine this way, and none of them gets a route out through it. A runtime on it reaches those three
as any container on the Compose network does; Prometheus is not on it. The loopback port stays, for the host.

The name ends in ``.invalid`` (RFC 6761), and the address writes it with a trailing dot: once the container
is gone, Docker passes the name on to the server's own resolvers, which must answer that no such name
exists. No search domain is tried after it, so nothing on the local network can answer in its place.

Without the setting (``faden dev``, where those services run on the host) nothing changes: no network, and
the address stays on 127.0.0.1 (``LLMService._extract_endpoint``).

At the backend's start, :func:`join_existing` brings the runtimes made before this into the network, and
publishes each one's address to the gateway again. ASVS 5.0 V13.2.1 (the engine reached only by the
services that call it), V16.5.3 (a missing runtime fails closed).

A runtime runs a model's code, and on the network it reaches the backend without nginx: without its limits,
its checks and the headers it sets. The backend tells such a request by its own address for it, against the
network's subnets (:func:`load_subnets`, :func:`over_network`). Until Docker has named them, the routing
table decides, closed: only the loopback and the networks of the interface with the default route count as
not over it. Over the network the backend answers only the routes the gateway calls there
(:func:`reachable_over_network`, ``web/middleware.py``), and a header that only nginx may set counts only for
a request that did not come that way (:func:`may_come_from_a_runtime`). ASVS 5.0 V4.1.3, V6.3.1, V13.4.5,
V16.5.3.
"""

from __future__ import annotations

import asyncio
import functools
import ipaddress
import logging
import re
import socket
import struct
import time
import uuid
from pathlib import Path
from typing import Any

from aiodocker.exceptions import DockerError
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from faden_backend.db.models.llm import LLMRuntime
from faden_backend.settings import settings

log = logging.getLogger(__name__)

#: The engine's port inside its container (``adapters/vllm.py``).
ENGINE_PORT = 8000
#: The label the backend gives a runtime's container (``adapters/vllm.py``).
RUNTIME_LABEL = "faden.runtime_id"


Subnet = ipaddress.IPv4Network | ipaddress.IPv6Network
#: The network's subnets as Docker gave them (:func:`load_subnets`); ``None`` until read in this process.
_subnets: tuple[Subnet, ...] | None = None
#: Seconds before Docker is asked again after it could not say, and how long it may take to answer.
RETRY_SECONDS = 30.0
DOCKER_TIMEOUT = 5.0
_next_try = 0.0
_loading: set[asyncio.Task[None]] = set()
#: This container's routing tables, for the decision until Docker has named the subnets.
ROUTES_V4 = Path("/proc/net/route")
ROUTES_V6 = Path("/proc/net/ipv6_route")
#: What the gateway asks the backend for, each time with a person's token (gateway ``rag_lite_client.py``): a
#: connection of the gateway's may arrive over the network, which it shares with the backend.
_GATEWAY_ROUTES = re.compile(r"/api/admin/rag/(?:search|searchable|documents/[^/]+/passage)")


class JoinRefusedError(RuntimeError):
    """The container was not put on the network; the message says why, without an address."""


def network() -> str:
    """The network to join; empty when there is none (``faden dev``)."""
    return (settings.runtime_network or "").strip()


def alias(runtime_id: uuid.UUID | str) -> str:
    """The runtime's name on the network: from its id, so a valid host name whatever the runtime is called."""
    return f"faden-runtime-{runtime_id}.invalid"


def address(runtime_id: uuid.UUID | str) -> str:
    """The engine's address on the network; the trailing dot keeps resolvers from trying search domains."""
    return f"http://{alias(runtime_id)}.:{ENGINE_PORT}"


def _due() -> bool:
    """Whether Docker is to be asked for the subnets now; noted as asked, so no other caller asks too."""
    global _next_try  # noqa: PLW0603 - one value per process
    if not network() or _subnets is not None or time.monotonic() < _next_try:
        return False
    _next_try = time.monotonic() + RETRY_SECONDS
    return True


async def _read_subnets(docker: Any) -> None:
    global _subnets  # noqa: PLW0603 - read once per process
    net = network()
    try:
        raw = await asyncio.wait_for(docker.inspect_network(net), DOCKER_TIMEOUT)
        found = tuple(
            ipaddress.ip_network(str(entry["Subnet"]), strict=False)
            for entry in (raw.get("IPAM") or {}).get("Config") or []
            if entry.get("Subnet")
        )
    except (DockerError, TimeoutError, ValueError, KeyError, TypeError, AttributeError) as exc:
        log.warning("The subnets of %s could not be read (%s); tried again later", net, type(exc).__name__)
        return
    if not found:
        log.warning("Docker names no subnet for %s; tried again later", net)
        return
    _subnets = found


async def load_subnets(docker: Any) -> None:
    """Read the network's subnets from Docker, at the backend's start before it serves.

    Within :data:`DOCKER_TIMEOUT`. A failure leaves them unread, and Docker is asked again after
    :data:`RETRY_SECONDS`; until then the routing table decides (:func:`over_network`).
    """
    if docker is not None and _due():
        await _read_subnets(docker)


def load_subnets_soon(docker: Any) -> None:
    """Have the subnets read in the background while they are unread; the request does not wait for Docker."""
    if docker is None or not _due():
        return
    task = asyncio.get_running_loop().create_task(_read_subnets(docker))
    _loading.add(task)
    task.add_done_callback(_loading.discard)


def _host_order(field: str) -> str:
    return socket.inet_ntoa(struct.pack("=L", int(field, 16)))  # as the kernel wrote it


def _routed_v4(text: str) -> set[Subnet]:
    """The networks on the interfaces with a default route, from ``/proc/net/route``."""
    out: set[str] = set()
    connected: list[tuple[str, Subnet]] = []
    for line in text.splitlines()[1:]:
        fields = line.split()
        if len(fields) < 8:
            continue
        iface, dest, gateway, mask = fields[0], fields[1], fields[2], fields[7]
        if dest == "00000000" and mask == "00000000":
            out.add(iface)
        elif int(gateway, 16) == 0:
            subnet = ipaddress.ip_network(f"{_host_order(dest)}/{_host_order(mask)}", strict=False)
            connected.append((iface, subnet))
    return {subnet for iface, subnet in connected if iface in out}


def _routed_v6(text: str) -> set[Subnet]:
    """The networks on the interfaces with a default route, from ``/proc/net/ipv6_route``."""
    out: set[str] = set()
    connected: list[tuple[str, Subnet]] = []
    for line in text.splitlines():
        fields = line.split()
        if len(fields) < 10:
            continue
        dest, length, hop, iface = fields[0], int(fields[1], 16), fields[4], fields[9]
        if int(dest, 16) == 0 and length == 0:
            out.add(iface)
        elif int(hop, 16) == 0:
            subnet = ipaddress.IPv6Network((ipaddress.IPv6Address(bytes.fromhex(dest)), length), strict=False)
            if not subnet.is_multicast and not subnet.is_link_local:
                connected.append((iface, subnet))
    return {subnet for iface, subnet in connected if iface in out}


def _routed() -> set[Subnet] | None:
    """The networks this container reaches the world through; ``None`` when neither table can be read."""
    found: set[Subnet] = set()
    read = False
    for path, parse in ((ROUTES_V4, _routed_v4), (ROUTES_V6, _routed_v6)):
        try:
            found |= parse(path.read_text(encoding="ascii"))
        except (OSError, ValueError, UnicodeError, struct.error):
            continue
        read = True
    if not read:
        _say_routes_unreadable()
        return None
    return found


@functools.cache
def _say_routes_unreadable() -> None:
    log.warning("Runtimes network: neither Docker nor the routing table says where a request came from")


def over_network(local: str | None) -> bool | None:
    """Whether a request that reached the backend at its own address *local* came over the network.

    *local* is the address the connection was made to (``scope["server"]``), which no header changes. Once
    Docker has named the network's subnets, an address in one of them. Until then the routing table decides,
    closed: an address outside the networks of the interface with the default route (where nginx is) counts
    as over it. ``None`` when the backend cannot tell: no address, a link-local one, which names no network
    (Compose has the backend listen on IPv4 only, where Docker gives out none), or no table to read. No
    without a network (``faden dev``), and for the loopback.
    """
    ip = _address(local) if network() else None
    if not network() or (ip is not None and ip.is_loopback):
        return False
    if ip is None or ip.is_link_local:
        return None
    if _subnets is not None:
        return _within(ip, _subnets)
    routed = _routed()
    return None if routed is None else not _within(ip, routed)


def _address(local: str | None) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """*local* as an address, an IPv4-mapped one as IPv4; ``None`` when it is none."""
    try:
        ip = ipaddress.ip_address((local or "").split("%", 1)[0])
    except ValueError:
        return None
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    return ip


def _within(ip: ipaddress.IPv4Address | ipaddress.IPv6Address, subnets: Any) -> bool:
    return any(ip.version == subnet.version and ip in subnet for subnet in subnets)


def may_come_from_a_runtime(local: str | None) -> bool:
    """Whether a request to the backend's address *local* may come from a runtime: over it, or cannot tell."""
    return over_network(local) is not False


def reachable_over_network(method: str, path: str) -> bool:
    """Whether the backend answers *method* *path* over the network: only the gateway's calls."""
    return method in ("GET", "POST") and _GATEWAY_ROUTES.fullmatch(path) is not None


def _joined(raw: dict[str, Any], net: str, name: str) -> bool | None:
    """Whether container *raw* is on *net* under *name*: True, False, or None when there without the name."""
    endpoint = ((raw.get("NetworkSettings") or {}).get("Networks") or {}).get(net)
    if endpoint is None:
        return False
    return True if name in (endpoint.get("Aliases") or []) else None


async def join(docker: Any, container_id: str, runtime_id: uuid.UUID | str) -> str | None:
    """Put the runtime's container on the network; its address there, or ``None`` without a network.

    A container already on it under the runtime's alias is left as it is. A container that is another
    runtime's (its label says so), one already there under another name, or a network Docker does not
    have raises :class:`JoinRefusedError`; a container Docker does not have raises its ``DockerError``
    404. A runtime the gateway cannot reach should not look as if it could.
    """
    net = network()
    if not net:
        return None
    name = alias(runtime_id)
    raw = await docker.inspect_container(container_id)
    owner = ((raw.get("Config") or {}).get("Labels") or {}).get(RUNTIME_LABEL)
    if owner is not None and owner != str(runtime_id):
        msg = "The container belongs to another runtime; save this runtime once to make its own."
        raise JoinRefusedError(msg)
    state = _joined(raw, net, name)
    if state is None:
        msg = f"The container is on {net} under another name; save the runtime to make it anew."
        raise JoinRefusedError(msg)
    if state is False:
        try:
            await docker.connect_with_endpoint(net, container_id, {"Aliases": [name]})
        except DockerError as exc:
            if exc.status == 404:
                msg = f"Docker has no network {net}; start the install with faden up."
                raise JoinRefusedError(msg) from exc
            raise
    return address(runtime_id)


async def join_existing(session: AsyncSession, docker: Any, gateway_sync: Any) -> list[str]:
    """Bring every Local Docker runtime's container into the network, and publish its address again.

    For the runtimes made before the network existed, and those the port move made again
    (``port_move.py``, which runs first). Each runtime is committed on its own; one that fails is logged and
    keeps its old address, and the rest go on. Returns the ids of the runtimes whose address is the
    network's now.
    """
    if not network():
        return []
    # Plain values, read once: a rollback below leaves no object to load again.
    rows = (
        await session.execute(
            select(LLMRuntime.id, LLMRuntime.name, LLMRuntime.container_ref, LLMRuntime.endpoint_url).where(
                LLMRuntime.execution_target != "node", LLMRuntime.container_ref.is_not(None),
            ),
        )
    ).all()
    done: list[str] = []
    for runtime_id, name, container_ref, endpoint_url in rows:
        ref = container_ref or ""
        if ref.startswith("node:"):
            continue
        try:
            url = await join(docker, ref, runtime_id)
            if url is None:  # pragma: no cover - network() was checked above
                continue
            if endpoint_url != url:
                await session.execute(
                    update(LLMRuntime).where(LLMRuntime.id == runtime_id).values(endpoint_url=url),
                )
                await session.commit()
                log.info("Runtime %s: reached on %s now", name, network())
        except DockerError as exc:
            if exc.status != 404:  # 404: no container; its start says so
                log.warning("Runtime %s: could not join %s: %s", name, network(), exc)
            continue
        except JoinRefusedError as exc:
            log.warning("Runtime %s: %s", name, exc)
            continue
        except Exception:  # one runtime (deleted meanwhile, say) does not stop the others
            await session.rollback()
            log.exception("Runtime %s: could not note its address on %s", name, network())
            continue
        await gateway_sync.set_instance_base_url(runtime_id=runtime_id, base_url=url)
        done.append(str(runtime_id))
    return done
