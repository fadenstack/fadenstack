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
network's subnets (:func:`load_subnets`, :func:`over_network`). Over the network it answers only the routes
the gateway calls there (:func:`reachable_over_network`, ``web/middleware.py``), and a header that only nginx
may set counts only for a request that did not come that way (:func:`may_come_from_a_runtime`). ASVS 5.0
V4.1.3, V6.3.1, V13.4.5.
"""

from __future__ import annotations

import ipaddress
import logging
import re
import time
import uuid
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


#: The network's subnets as Docker gave them (:func:`load_subnets`); ``None`` until read in this process.
_subnets: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] | None = None
#: Seconds before Docker is asked again after it could not say.
RETRY_SECONDS = 30.0
_next_try = 0.0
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


async def load_subnets(docker: Any) -> None:
    """Read the network's subnets from Docker, once per process, for :func:`may_come_from_a_runtime`.

    A failure leaves them unread, and Docker is asked again after :data:`RETRY_SECONDS`. Until then the
    backend cannot tell (:func:`over_network`).
    """
    global _subnets, _next_try  # noqa: PLW0603 - read once per process
    net = network()
    if not net or _subnets is not None or docker is None:
        return
    if time.monotonic() < _next_try:
        return
    _next_try = time.monotonic() + RETRY_SECONDS
    try:
        raw = await docker.inspect_network(net)
        found = tuple(
            ipaddress.ip_network(str(entry["Subnet"]), strict=False)
            for entry in (raw.get("IPAM") or {}).get("Config") or []
            if entry.get("Subnet")
        )
    except (DockerError, ValueError, KeyError, TypeError, AttributeError) as exc:
        log.warning("The subnets of %s could not be read (%s); tried again later", net, type(exc).__name__)
        return
    if not found:
        log.warning("Docker names no subnet for %s; its requests are not told apart", net)
        return
    _subnets = found


def over_network(local: str | None) -> bool | None:
    """Whether a request that reached the backend at its own address *local* came over the network.

    *local* is the address the connection was made to (``scope["server"]``), which no header changes.
    ``None`` when the backend cannot tell: the subnets unread, no address, or a link-local one, which names no
    network (Compose has the backend listen on IPv4 only, where Docker gives out none). No without a network
    (``faden dev``), and for the loopback.
    """
    if not network():
        return False
    if not local:
        return None
    try:
        ip = ipaddress.ip_address(local.split("%", 1)[0])
    except ValueError:
        return None
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if ip.is_loopback:
        return False
    if ip.is_link_local or _subnets is None:
        return None
    return any(ip.version == subnet.version and ip in subnet for subnet in _subnets)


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
