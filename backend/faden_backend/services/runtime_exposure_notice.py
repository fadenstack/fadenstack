"""Told to administrators while runtimes serve their model on the network without a credential.

The engines Fadenstack starts ask no credential of a caller (``llm/port_bind.py``). From
0.7.4 a runtime serves only on this server's loopback address (Local Docker) or behind its
machine's model-TLS proxy (a joined machine). Two kinds can still serve on the network until
an administrator saves them once (``names``):

- a runtime on a machine whose agent made the engine without the proxy (``machine_tls``
  false, what the agent last answered) that runs, or whose stop the agent has not confirmed;
  its start and restart are refused already (``LLMService._check_machine_bind``), but it
  goes on serving until it is saved or stopped;
- a Local Docker runtime whose running container still publishes the engine's port beyond
  loopback, such as one whose move at the update failed (``llm/port_move.py``).

A machine runtime is read from the database; a Local Docker runtime from this server's
Docker, as the database does not hold what a container publishes. What cannot be checked is
named too, as not checked (``unchecked``): an empty notice must mean every runtime was checked
and found closed.

- a Local Docker runtime the database shows as running, starting or stopping whose container
  Docker cannot read; one Docker reports gone (404) serves nothing;
- a machine runtime made without the proxy whose status is error (its machine went offline, a
  command failed, or its container keeps restarting), unless its agent's last word on it was
  that the container stopped or is gone (``infra_node_event``: ``workload.health.stopped``,
  ``workload.health.missing``, ``workload.stopped``). With no such word kept, it is named.

Names only, no addresses or settings. The console words one text per code, so the code says
which lists the notice holds (:data:`CODE`, :data:`CODE_UNCHECKED`, :data:`CODE_BOTH`); it is
an error. ASVS 5.0 V13.2.1, V12.3.1, V16.5.3.
"""

from __future__ import annotations

import logging
from typing import Any

from aiodocker.exceptions import DockerError
from sqlalchemy import select

from faden_backend.db.models.llm import LLMRuntime, RuntimeStatus
from faden_backend.db.models.node_control import InfraNodeEvent
from faden_backend.services.extensions import AdminNotice
from faden_backend.services.llm import port_bind

log = logging.getLogger(__name__)

#: Runtimes that serve on the network (``names``).
CODE = "runtime_serves_on_network"
#: Runtimes whose container could not be checked (``unchecked``).
CODE_UNCHECKED = "runtime_serves_unchecked"
#: Both lists (``names`` and ``unchecked``).
CODE_BOTH = "runtime_serves_on_network_and_unchecked"
CODES = (CODE, CODE_UNCHECKED, CODE_BOTH)
SEPARATOR = ", "

#: Until a stop is confirmed (a machine's agent answers it later), the engine may still serve.
_SERVING = frozenset({RuntimeStatus.RUNNING, RuntimeStatus.STARTING, RuntimeStatus.STOPPING})
_OPEN, _CLOSED, _UNCHECKED = "open", "closed", "unchecked"
#: The agent's events that say a workload's container stopped or is gone.
_REPORTED_DOWN = frozenset({"workload.health.stopped", "workload.health.missing", "workload.stopped"})


def plain_on_machine(runtime: LLMRuntime) -> bool:
    """A machine's engine made without the model-TLS proxy that serves now."""
    return runtime.execution_target == "node" and not runtime.machine_tls and runtime.status in _SERVING


async def unknown_on_machine(session: Any, runtime: LLMRuntime) -> bool:
    """A machine's engine made without the proxy, in error, that its agent did not last report down."""
    if runtime.execution_target != "node" or runtime.machine_tls or runtime.status != RuntimeStatus.ERROR:
        return False
    query = select(InfraNodeEvent.event_type).where(
        InfraNodeEvent.correlation_id == str(runtime.id), InfraNodeEvent.event_type.like("workload.%"),
    )
    if runtime.assigned_node_id is not None:
        query = query.where(InfraNodeEvent.node_id == runtime.assigned_node_id)
    # One batch of events shares its arrival time: the agent's own time stamp orders them.
    newest = (InfraNodeEvent.created_at.desc(), InfraNodeEvent.payload_json["ts"].astext.desc())
    last = await session.scalar(query.order_by(*newest).limit(1))
    return last not in _REPORTED_DOWN


def _on_this_docker(runtime: LLMRuntime) -> bool:
    ref = runtime.container_ref or ""
    return runtime.execution_target != "node" and bool(ref) and not ref.startswith("node:")


async def _here(docker: Any, runtime: LLMRuntime) -> str:
    """Whether a Local Docker runtime's container serves beyond loopback: open, closed or unchecked."""
    if docker is None:
        return _UNCHECKED if runtime.status in _SERVING else _CLOSED
    try:
        raw = await docker.inspect_container(runtime.container_ref)
    except Exception as exc:
        if isinstance(exc, DockerError) and exc.status == 404:  # gone: it serves nothing
            return _CLOSED
        log.debug("Runtime %s: container %s not read for the notice", runtime.name, runtime.container_ref)
        return _UNCHECKED if runtime.status in _SERVING else _CLOSED
    running = bool((raw.get("State") or {}).get("Running"))
    return _OPEN if running and port_bind.open_bindings(raw) else _CLOSED


async def notices(session: Any, *, docker: Any = None) -> list[AdminNotice]:
    """The notice, while any runtime serves on the network or could not be checked."""
    rows = await session.scalars(select(LLMRuntime).order_by(LLMRuntime.name))
    named: list[str] = []
    unchecked: list[str] = []
    for runtime in rows:
        if plain_on_machine(runtime):
            named.append(runtime.name)
        elif await unknown_on_machine(session, runtime):
            unchecked.append(runtime.name)
        elif _on_this_docker(runtime):
            found = await _here(docker, runtime)
            if found == _OPEN:
                named.append(runtime.name)
            elif found == _UNCHECKED:
                unchecked.append(runtime.name)
    params: dict[str, str | int] = {}
    if named:
        params["names"] = SEPARATOR.join(named)
    if unchecked:
        params["unchecked"] = SEPARATOR.join(unchecked)
    if not params:
        return []
    code = CODE_BOTH if named and unchecked else CODE if named else CODE_UNCHECKED
    return [AdminNotice(code=code, severity="error", params=params)]
