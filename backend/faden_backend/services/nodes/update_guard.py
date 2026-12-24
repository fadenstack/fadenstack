"""System updates wait until a machine serves no model copies.

An update can restart the container runtime or the GPU driver, and a reboot stops all that runs.
So ``apply_system_updates`` (Install, and Reboot Now) is refused while the machine serves copies:

- a model runtime placed on it and not stopped (``LLMRuntime.assigned_node_id``): a drain does not
  move it, so it is stopped first;
- a cluster that is not stopped: the machine is drained first, and its drain done (no copies left,
  ``membership.advance``). The cluster's head cannot be drained, so its cluster is stopped first.

Read from what the server stores: the request never waits on the machine. The agent checks again
on the machine (agent ``dispatcher.py``, ``_serving_refusal``).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import select

from faden_backend.db.models.llm import LLMRuntime, RuntimeStatus
from faden_backend.services.inference.membership import _cluster_of, _drain_of, _name, cluster_state

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from faden_backend.db.models.node_control import InfraNode

#: A runtime in these states runs on its machine, or is about to.
_RUNTIME_UP = (RuntimeStatus.CREATING, RuntimeStatus.STARTING, RuntimeStatus.RUNNING, RuntimeStatus.STOPPING)
#: A drain in these states has no copies left on the machine.
_EMPTIED = frozenset({"drained", "leaving"})


async def system_update_refusal(session: AsyncSession, node: InfraNode) -> str | None:
    """Why *node* must not install system updates or reboot now; None when it may."""
    return await _runtime_refusal(session, node) or await _cluster_refusal(session, node)


async def _runtime_refusal(session: AsyncSession, node: InfraNode) -> str | None:
    """A model runtime placed on *node* runs, or is about to: a drain does not move it."""
    runtimes = list((await session.execute(
        select(LLMRuntime.name)
        .where(LLMRuntime.assigned_node_id == node.id, LLMRuntime.status.in_(_RUNTIME_UP))
        .order_by(LLMRuntime.name),
    )).scalars().all())
    if not runtimes:
        return None
    one = len(runtimes) == 1
    return (
        f"{_name(node)} runs {len(runtimes)} model {'runtime' if one else 'runtimes'} "
        f"({', '.join(runtimes)}). Stop {'it' if one else 'them'} before installing updates or rebooting: "
        "a drain does not move them."
    )


async def _cluster_refusal(session: AsyncSession, node: InfraNode) -> str | None:
    """*node* is in a cluster that is not stopped, and its drain is not done."""
    found = await _cluster_of(session, node.id)
    if found is None:
        return None
    environment, member = found
    state = cluster_state(environment)
    drain = _drain_of(member) or {}
    name = _name(node)
    if state == "stopped":
        refusal = None
    elif environment.head_node_id == node.id:
        refusal = (
            f"{name} is the head of {environment.name}: installing updates or rebooting it stops the "
            f"cluster. Stop {environment.name} first."
        )
    elif node.draining and (drain.get("state") in _EMPTIED or state == "pending"):
        # A cluster meant to run and never started keeps no drain record (start_drain): the flag is all.
        refusal = None
    elif state != "running":
        refusal = (
            f"{name} is in {environment.name}, which is {state} right now. Stop {environment.name} first."
        )
    elif node.draining:
        left = drain.get("left")
        count = f": {left} {'copy' if left == 1 else 'copies'} left" if isinstance(left, int) else ""
        refusal = f"{name} is still draining{count}. Wait until no copies are left on it."
    else:
        refusal = (
            f"{name} serves model copies in {environment.name}. Drain it first, and wait until no copies "
            "are left."
        )
    return refusal
