"""System updates wait until a machine serves no model copies.

An update can restart the container runtime or the GPU driver, and a reboot stops all that runs.
So ``apply_system_updates`` (Install, and Reboot Now) is refused while the machine serves copies:

- a model runtime placed on it and not stopped (``LLMRuntime.assigned_node_id``), or a vLLM
  container found on it that Fadenstack routes (an open ``InferenceAdoption``): a drain moves
  neither, so they are stopped, or no longer routed, first;
- a cluster it is in that is not stopped: the machine is drained first, and its drain done (no
  copies left, ``membership.advance``). A cluster's head cannot be drained, so its cluster is
  stopped first. Every cluster the machine is in counts.

Read from what the server stores: the request never waits on the machine. The agent checks again
on the machine (agent ``dispatcher.py``, ``_serving_refusal``): its own model containers, and a
running Ray runtime unless the server confirms the drain (``drain_checked``). That confirmation is
given only where the stored state proves it: every cluster the machine is in has stopped, or its
drain there has no copies left. A machine in no cluster, a cluster still stopping, or one meant to
run and not up gets none, and the machine's own check decides.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, NamedTuple

from sqlalchemy import select

from faden_backend.db.models.inference import (
    OPEN_ADOPTION_STATES,
    InferenceAdoption,
    InferenceEnvironment,
    InferenceEnvironmentNode,
)
from faden_backend.db.models.llm import LLMRuntime, RuntimeStatus
from faden_backend.services.inference.membership import _drain_of, _name, cluster_state

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from faden_backend.db.models.node_control import InfraNode

#: A runtime in these states runs on its machine, or is about to.
_RUNTIME_UP = (RuntimeStatus.CREATING, RuntimeStatus.STARTING, RuntimeStatus.RUNNING, RuntimeStatus.STOPPING)
#: A drain in these states has no copies left on the machine.
_EMPTIED = frozenset({"drained", "leaving"})


class UpdateCheck(NamedTuple):
    """Whether a machine may install system updates or reboot now."""

    #: Why it must not; None when it may.
    refusal: str | None
    #: The stored state proves it holds no cluster copies, so the machine may skip its Ray check.
    drain_checked: bool


async def system_update_check(session: AsyncSession, node: InfraNode) -> UpdateCheck:
    """Whether *node* may install system updates or reboot now, from what the server stores."""
    refusal = await _runtime_refusal(session, node) or await _adoption_refusal(session, node)
    if refusal:
        return UpdateCheck(refusal, drain_checked=False)
    rows = (await session.execute(
        select(InferenceEnvironmentNode, InferenceEnvironment)
        .join(InferenceEnvironment, InferenceEnvironment.id == InferenceEnvironmentNode.environment_id)
        .where(InferenceEnvironmentNode.node_id == node.id)
        .order_by(InferenceEnvironment.name),
    )).all()
    if not rows:
        return UpdateCheck(None, drain_checked=False)
    proven = True
    for member, environment in rows:
        refusal, emptied = _cluster_refusal(node, environment, member)
        if refusal:
            return UpdateCheck(refusal, drain_checked=False)
        proven = proven and emptied
    return UpdateCheck(None, drain_checked=proven)


def _each(names: list[str]) -> tuple[str, str]:
    """The pronoun and plural ending for *names*: ("it", "") for one, ("them", "s") for more."""
    return ("it", "") if len(names) == 1 else ("them", "s")


async def _runtime_refusal(session: AsyncSession, node: InfraNode) -> str | None:
    """A model runtime placed on *node* runs, or is about to: a drain does not move it."""
    runtimes = list((await session.execute(
        select(LLMRuntime.name)
        .where(LLMRuntime.assigned_node_id == node.id, LLMRuntime.status.in_(_RUNTIME_UP))
        .order_by(LLMRuntime.name),
    )).scalars().all())
    if not runtimes:
        return None
    it, s = _each(runtimes)
    return (
        f"{_name(node)} runs {len(runtimes)} model runtime{s} ({', '.join(runtimes)}). Stop {it} before "
        f"installing updates or rebooting: a drain does not move {it}."
    )


async def _adoption_refusal(session: AsyncSession, node: InfraNode) -> str | None:
    """A vLLM container found on *node* is routed by Fadenstack: a drain does not move it."""
    aliases = list((await session.execute(
        select(InferenceAdoption.alias)
        .where(InferenceAdoption.node_id == node.id, InferenceAdoption.state.in_(OPEN_ADOPTION_STATES))
        .order_by(InferenceAdoption.alias),
    )).scalars().all())
    if not aliases:
        return None
    it, s = _each(aliases)
    return (
        f"{_name(node)} runs {len(aliases)} vLLM container{s} that Fadenstack routes ({', '.join(aliases)}). "
        f"Stop routing {it} (vLLM on this machine) before installing updates or rebooting: a drain does not "
        f"move {it}."
    )


def _cluster_refusal(
    node: InfraNode, environment: InferenceEnvironment, member: InferenceEnvironmentNode,
) -> tuple[str | None, bool]:
    """(Why *node* must not update now because of this cluster, or None; whether it holds no copies there)."""
    state = cluster_state(environment)
    name, env = _name(node), environment.name
    drain: dict[str, Any] = _drain_of(member) or {}
    drain_state = drain.get("state")
    if state == "stopped":
        # Meant to stop. Proven only once it has stopped: while it tears down, copies may still run.
        return None, str(environment.status) == "stopped"
    if environment.head_node_id == node.id:
        return (
            f"{name} is the head of {env}: installing updates or rebooting it stops the cluster. "
            f"Stop {env} first."
        ), False
    if node.draining and drain_state in _EMPTIED:
        return None, True
    if node.draining and state == "pending" and not drain:
        # Meant to run and not up (never started, or no head bound): a drain keeps no record there
        # (membership.start_drain). Allowed, unproven: the machine's own check decides.
        return None, False
    if state != "running":
        return f"{name} is in {env}, which is {state} right now. Stop {env} first.", False
    return _running_cluster_refusal(node, env, drain), False


def _running_cluster_refusal(node: InfraNode, env: str, drain: dict[str, Any]) -> str:
    """Why *node* must not update while it is in the running cluster *env*."""
    name = _name(node)
    drain_state = drain.get("state")
    if drain_state == "failed":
        detail = str(drain.get("message") or "").strip().rstrip(".")
        because = f": {detail}" if detail else ""
        return f"Draining {name} out of {env} failed{because}. Stop the drain and drain it again."
    if drain_state == "resuming":
        return (
            f"{name} is rejoining {env} and takes copies again. Drain it first, and wait until no copies "
            "are left."
        )
    if node.draining and not drain:
        # Not in Ray when the drain started (membership.start_drain): nothing will empty it, and the
        # health check may let it rejoin.
        return (
            f"{name} is marked as draining, but {env} has no drain for it: it was not in the cluster when "
            f"the drain started. Stop {env}, or remove {name} from it, first."
        )
    if node.draining:
        left = drain.get("left")
        count = f": {left} {'copy' if left == 1 else 'copies'} left" if isinstance(left, int) else ""
        return f"{name} is still draining{count}. Wait until no copies are left on it."
    return f"{name} serves model copies in {env}. Drain it first, and wait until no copies are left."
