"""Local Docker runtimes made on the network are made again on the loopback address, at the backend's start.

Before 0.7.4 a runtime on this server's Docker published its engine's port on
every address (``adapters/vllm.py``), and the engine asks no credential of a
caller. A runtime saved since publishes it on 127.0.0.1 only (``port_bind.py``),
and its start refuses a container made the old way.

So that an update closes the port without a save, the backend looks at each
such runtime's container when it starts and makes it again with the same
settings and its ports on 127.0.0.1 (``services/docker/recreate.py``). A
running one is stopped and the new one started: the model loads again. A
stopped one stays stopped. One that cannot be made again is left as it was,
running if it ran, and the runtime's message says to save it once. Each move
is an audit event (``llm.runtime.port_moved``), and so is each failure.

A running container is made again with the command it runs, whether or not
its settings would start today (``runtime_guard``): it runs nothing it did not
run before. Its audit event then says so (``guard_refuses_start``), the
administrators' notice keeps naming it (``services/runtime_settings_notice.py``),
and its next start, restart or save is checked as before. ASVS 5.0 V12.3.1.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from typing import Any

from aiodocker.exceptions import DockerError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from faden_backend.db.dao.audit_dao import AuditDAO
from faden_backend.db.models.containers import AuditResult
from faden_backend.db.models.llm import LLMRuntime, RuntimeStatus
from faden_backend.services.docker import recreate
from faden_backend.services.llm import port_bind, runtime_guard

log = logging.getLogger(__name__)

ACTION = "llm.runtime.port_moved"
#: The name a container waits under while it is replaced (``recreate.aside_name``).
_ASIDE = re.compile(r"-replaced-[0-9a-f]{8}$")


@dataclass(slots=True)
class Moved:
    """One runtime looked at: moved, or why not."""

    runtime_id: str
    ports: list[str]
    container_id: str | None = None
    error: str | None = None
    #: Its settings would not start today: it runs on with them, made again as it ran.
    guard_refuses: bool = False


def loopback_ports(ports: dict[str, list[dict[str, str]]]) -> dict[str, list[dict[str, str]]]:
    """The same ports, each published on 127.0.0.1."""
    loopback = port_bind.LOOPBACK_BIND
    return {
        port: [{"HostIp": loopback, "HostPort": str((b or {}).get("HostPort") or "")} for b in binds]
        for port, binds in ports.items()
    }


async def _image(docker: Any, raw: dict[str, Any]) -> dict[str, Any]:
    try:
        return await docker.inspect_image(raw.get("Image", ""))
    except DockerError:
        return {}  # gone: the new container is made from the reference it was made from


async def move_container(docker: Any, raw: dict[str, Any]) -> dict[str, Any]:
    """Make the container *raw* again with its ports on 127.0.0.1; the new one's inspect.

    It keeps its name, start state and everything else it was made with; on
    failure the old one is back as it was (``recreate.replace``).
    """
    image = await _image(docker, raw)
    edit = recreate.own_settings(raw, image)
    edit.name = _ASIDE.sub("", edit.name)  # a move cut short last time left it under this name
    edit.ports = loopback_ports(edit.ports)
    config, others = recreate.replacement(raw, image, edit)
    return await recreate.replace(docker, raw, config, others, name=edit.name, start=edit.start)


async def _record(session: AsyncSession, runtime: LLMRuntime, moved: Moved) -> None:
    await AuditDAO(session).log(
        action=ACTION,
        target_type="llm_runtime",
        target_id=str(runtime.id),
        result=AuditResult.DENY if moved.error else AuditResult.ALLOW,
        actor_id=None,
        severity="high" if moved.error else "normal",
        metadata_json=json.dumps({
            "runtime": runtime.name,
            "ports": moved.ports,
            **({"container": moved.container_id[:12]} if moved.container_id else {}),
            **({"error": moved.error} if moved.error else {}),
            **({"guard_refuses_start": True} if moved.guard_refuses else {}),
        }),
    )


def _endpoint(new: dict[str, Any]) -> str | None:
    from faden_backend.services.llm.service import LLMService  # noqa: PLC0415 - a heavy import, only when one moved

    return LLMService._extract_endpoint(new)  # noqa: SLF001 - the runtime's own reading of its address


async def move_runtime_ports(session: AsyncSession, docker: Any) -> list[Moved]:
    """Make every Local Docker runtime's container that publishes beyond loopback again, on 127.0.0.1.

    Each runtime is committed on its own: one that fails, or a stop half way,
    leaves the others as moved.
    """
    rows = (
        await session.execute(
            select(LLMRuntime).where(
                LLMRuntime.execution_target != "node", LLMRuntime.container_ref.is_not(None),
            ),
        )
    ).scalars().all()
    done: list[Moved] = []
    for runtime in rows:
        ref = runtime.container_ref or ""
        if ref.startswith("node:"):
            continue
        try:
            raw = await docker.inspect_container(ref)
        except DockerError:
            continue  # no container: its start says so
        ports = port_bind.open_bindings(raw)
        if not ports:
            continue
        moved = Moved(runtime_id=str(runtime.id), ports=ports)
        try:
            runtime_guard.check_start(runtime.provider_config, runtime.generic_config)
        except runtime_guard.RuntimeStartRefused:
            moved.guard_refuses = True
        try:
            new = await move_container(docker, raw)
        except Exception as exc:  # the others are still moved; this one says why
            moved.error = f"{type(exc).__name__}: {exc}"[:500]
            log.warning("Runtime %s: its container could not be made again on 127.0.0.1: %s",
                        runtime.name, exc)
            runtime.status_message = (
                "Its port could not be moved to this machine's loopback address at the update ("
                + moved.error + "). Save the runtime once."
            )
        else:
            moved.container_id = str(new.get("Id") or "")
            runtime.container_ref = moved.container_id
            runtime.endpoint_url = _endpoint(new) or runtime.endpoint_url
            if (new.get("State") or {}).get("Running"):
                runtime.status = RuntimeStatus.STARTING  # the model loads again
            log.info("Runtime %s: its container publishes %s on 127.0.0.1 now",
                     runtime.name, ", ".join(ports))
        await session.commit()
        await _record(session, runtime, moved)
        done.append(moved)
    return done
