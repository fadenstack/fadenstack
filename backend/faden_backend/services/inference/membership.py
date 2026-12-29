"""Machines joining and leaving a running cluster, and draining one.

Draining a machine moves its models' copies to the cluster's other machines
and keeps new ones from landing on it -- before maintenance, or before it
leaves the cluster. The work is split between Ray and Fadenstack:

- Ray: a machine drained in GCS gets no new work, and Serve (with the patch
  the agent installs, ``faden_agent/ray/serve_drain_patch.py``) moves each
  copy by starting its replacement elsewhere, waiting until it serves, and
  only then stopping the old one. Nothing is stopped early. Serve's
  controller loads the patch when it starts; a drain never restarts it for
  that, and a drain that would need the patch is refused (:func:`drain_plan`).
- Fadenstack: say beforehand which copies can move and which cannot
  (:func:`plan_drain`: a copy needs room for all of its GPU bundles on the
  other machines, and a copy spread over two machines needs room for both
  halves -- in Ray's GPU shares and in the memory vLLM asks for, which on a
  GB10's unified memory is what the share does not cover), ask before
  anything would stop, stop the copies that cannot move
  when the operator agreed, and follow the drain until the machine is empty
  -- then, for a removal, take it out of Ray and out of the cluster.

The steps run in the cluster's health check (``RayEnvironmentManager._check``),
from the record this module keeps on the machine's membership row
(``observed_json["drain"]``). Not in the cluster's observed state: the
reconciler rewrites that whole document from the copy it loaded when its
pass began, and a drain recorded meanwhile by the console was lost (seen on
the DGX pair). Nothing else writes the membership row, and the steps here
read it again before they write. A drain cannot be undone in Ray; stopping
one has the machine leave Ray and join again.

Adding a machine to a running cluster gives it a binding on the cluster's
network (checked by a TCP challenge to the head), and the next pass of the
reconciler brings it up the way the cluster came up: runtime image (from a
peer), container, ``ray start``. The models' files follow from the deployment
reconciler. Copies already running stay as they are -- a running engine never
grows -- so the machine serves new copies and new models.
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from faden_backend.db.dao.inference_dao import EnvironmentNodeDAO
from faden_backend.db.models.inference import (
    DeploymentDesiredState,
    DeploymentPhase,
    InferenceDeployment,
    InferenceEnvironment,
    InferenceEnvironmentNode,
)
from faden_backend.db.models.node_control import InfraNode

log = logging.getLogger(__name__)

#: The agent can drain its machine out of a cluster (agent 0.2.6).
CAPABILITY = "ray_drain"
#: Apps Fadenstack deploys are named ``faden-<deployment id>``.
APP_PREFIX = "faden-"
#: Statuses in which the cluster runs on its machines.
_UP = frozenset({"ready", "degraded"})
#: Ray states of a machine that can take a copy.
_SCHEDULABLE = frozenset({"RUNNING", "IDLE"})
#: After this long a copy that should have moved is reported as stuck.
_STUCK_AFTER = timedelta(minutes=30)
_EPS = 1e-6
#: The resource name memory goes by in a plan's fit (bytes).
_VRAM = "_vram_bytes"


class MembershipError(Exception):
    """A membership change cannot be made now; the message says why."""

    def __init__(self, message: str, *, status_code: int = 409, plan: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.plan = plan


def supported(capabilities: dict | None) -> bool:
    """Whether a machine's agent can drain it out of a cluster."""
    try:
        return int((capabilities or {}).get(CAPABILITY) or 0) >= 1
    except (TypeError, ValueError):
        return False


def _name(node: InfraNode | None, fallback: Any = None) -> str:
    if node is None:
        return str(fallback)
    return str(node.agent_id or node.host or node.id)


def _now() -> datetime:
    return datetime.now(tz=UTC)


# ---------------------------------------------------------------------------
# Which copies can move
# ---------------------------------------------------------------------------


def _demand(resources: dict[str, Any] | None) -> dict[str, float]:
    out: dict[str, float] = {}
    for key, value in (resources or {}).items():
        try:
            amount = float(value)
        except (TypeError, ValueError):
            continue
        if amount > 0:
            out[str(key)] = amount
    return out


def _fits(free: dict[str, float], need: dict[str, float]) -> bool:
    return all(free.get(k, 0.0) + _EPS >= v for k, v in need.items())


def _take(free: dict[str, float], need: dict[str, float]) -> None:
    for key, value in need.items():
        free[key] = free.get(key, 0.0) - value


def _fit(bundles: list[dict[str, float]], free: dict[str, dict[str, float]], strategy: str | None) -> dict[int, str] | None:
    """Where *bundles* would go on the machines in *free* (mutated on success), or ``None``.

    Close to how Ray places a placement group: PACK (Serve LLM's default)
    tries one machine for everything and spills over; STRICT_PACK needs one
    machine; SPREAD prefers distinct machines; STRICT_SPREAD needs them.
    """
    order = sorted(free, key=lambda n: (-free[n].get("GPU", 0.0), n))
    strategy = (strategy or "PACK").upper()
    if strategy in ("PACK", "STRICT_PACK"):
        total: dict[str, float] = {}
        for need in bundles:
            for key, value in need.items():
                total[key] = total.get(key, 0.0) + value
        for node in order:
            if _fits(free[node], total):
                _take(free[node], total)
                return {i: node for i in range(len(bundles))}
        if strategy == "STRICT_PACK":
            return None
    trial = {node: dict(available) for node, available in free.items()}
    placed: dict[int, str] = {}
    used: set[str] = set()
    for index, need in sorted(enumerate(bundles), key=lambda item: -item[1].get("GPU", 0.0)):
        fitting = [n for n in order if _fits(trial[n], need)]
        if strategy in ("SPREAD", "STRICT_SPREAD"):
            fresh = [n for n in fitting if n not in used]
            if strategy == "STRICT_SPREAD" or fresh:
                fitting = fresh
        if not fitting:
            return None
        node = fitting[0]
        _take(trial[node], need)
        placed[index] = node
        used.add(node)
    free.clear()
    free.update(trial)
    return placed


def _gpus(text: float) -> str:
    return f"{text:g}"


def _gb(value: float) -> str:
    return f"{value / 1e9:.0f} GB"


def memory_fraction(spec: dict[str, Any] | None) -> float:
    """The share of a GPU's memory each of a copy's engines asks for, as the compiler sets it.

    A copy sharing a GPU uses at most its share; a whole one what the spec
    asks, or the compiler's default (``compiler._engine_kwargs``).
    """
    from faden_backend.services.inference.drivers.ray.compiler import (  # noqa: PLC0415
        DEFAULT_GPU_MEMORY_UTILIZATION,
    )

    spec = spec or {}
    try:
        gpus = float(((spec.get("resources") or {}).get("replica") or {}).get("gpus") or 1)
    except (TypeError, ValueError):
        gpus = 1.0
    asked = ((spec.get("engine") or {}).get("config") or {}).get("gpu_memory_utilization")
    asked = float(asked) if isinstance(asked, (int, float)) and not isinstance(asked, bool) and asked > 0 else None
    if 0 < gpus < 1:
        return min(asked, round(gpus, 2)) if asked else round(gpus, 2)
    return asked or DEFAULT_GPU_MEMORY_UTILIZATION


def plan_drain(
    placement: dict[str, Any],
    target: str,
    *,
    deployments: dict[str, dict[str, Any]] | None = None,
    names: dict[str, str] | None = None,
    memory: dict[str, dict[str, float]] | None = None,
) -> dict[str, Any]:
    """Which copies on Ray node *target* can move to the other machines, from DESCRIBE_RAY_PLACEMENT.

    *deployments* -- by Serve app name -- gives each copy its deployment's id
    and name, optionally ``ready_nodes`` (the Ray nodes holding its model's
    files: a copy moved anywhere else could not load) and ``memory_fraction``
    (what each of its engines asks of a GPU's memory). *memory* -- by Ray node
    id -- gives each machine's ``free`` and ``total`` GPU memory in bytes, as
    its agent last reported: Ray's GPU share does not account for it, and on
    the DGX pair a copy that fitted the share failed to start for memory
    ("Free memory on device ... less than desired"). *names* gives Ray node
    ids readable names.
    """
    deployments = deployments or {}
    names = names or {}
    memory = memory or {}
    free = {
        str(n.get("node_id")): {k: float(v) for k, v in (n.get("available") or {}).items()}
        for n in placement.get("nodes") or []
        if n.get("node_id") and n.get("node_id") != target and n.get("status") in _SCHEDULABLE
    }
    for node_id, available in free.items():
        if (memory.get(node_id) or {}).get("free") is not None:
            available[_VRAM] = float(memory[node_id]["free"])
    totals = [float(m["total"]) for m in memory.values() if m.get("total")]
    device_total = max(totals) if totals else None
    affected = []
    others = 0
    for replica in placement.get("replicas") or []:
        bundles = [b for b in replica.get("bundles") or [] if isinstance(b, dict)]
        where = {str(b.get("node_id")) for b in bundles if b.get("node_id")}
        if replica.get("node_id"):
            where.add(str(replica["node_id"]))
        if target not in where:
            continue
        needs = [_demand(b.get("resources")) for b in bundles]
        gpus = sum(n.get("GPU", 0.0) for n in needs)
        if gpus <= 0:
            # The router and other small parts: Serve moves them too, and
            # they need no GPU, so there is always room.
            others += 1
            continue
        affected.append((replica, needs, gpus, where))

    copies = []
    for replica, needs, gpus, where in sorted(affected, key=lambda item: (-item[2], str(item[0].get("app")))):
        app = str(replica.get("app") or "")
        info = deployments.get(app) or {}
        ready = info.get("ready_nodes")
        fraction = info.get("memory_fraction")
        wanted = None
        if fraction and device_total and any(_VRAM in a for a in free.values()):
            # Each engine (one per GPU bundle) asks for this much of the
            # device's memory, wherever it starts.
            wanted = float(fraction) * device_total
            needs = [{**need, _VRAM: wanted} if need.get("GPU") else need for need in needs]
        pool = free if ready is None else {n: a for n, a in free.items() if n in ready}
        gpu_only = None
        if wanted is not None and pool:
            gpu_only = _fit([{k: v for k, v in n.items() if k != _VRAM} for n in needs],
                            {n: {k: v for k, v in a.items() if k != _VRAM} for n, a in pool.items()},
                            replica.get("strategy"))
        placed = _fit(needs, pool, replica.get("strategy")) if pool else None
        if placed is not None and pool is not free:
            for node, available in pool.items():  # what the copy took, taken from everyone's view
                free[node] = available
        entry: dict[str, Any] = {
            "app": app,
            "deployment_id": info.get("deployment_id"),
            "name": info.get("name") or app,
            "replica_id": replica.get("replica_id"),
            "actor_name": replica.get("actor_name"),
            "state": replica.get("state"),
            "gpus": round(gpus, 4),
            "spans": sorted(names.get(n, n) for n in where),
            "moves": placed is not None,
            "to": sorted({names.get(n, n) for n in (placed or {}).values()}),
            "reason": None,
        }
        if placed is None:
            if not free:
                entry["reason"] = "The cluster has no other machine that can take it."
            elif ready is not None and not pool:
                entry["reason"] = "No other machine holds this model's files yet."
            elif gpu_only is not None:
                most = max((a.get(_VRAM, 0.0) for a in pool.values()), default=0.0)
                entry["reason"] = (
                    f"It needs about {_gb(wanted)} of GPU memory; the most another machine has free is {_gb(most)}."
                )
            else:
                most = max((a.get("GPU", 0.0) for a in (pool or free).values()), default=0.0)
                entry["reason"] = (
                    f"It needs {_gpus(gpus)} GPU; the most another machine has free is {_gpus(round(most, 4))} GPU."
                )
        copies.append(entry)
    return {
        "copies": copies,
        "moving": sum(1 for c in copies if c["moves"]),
        "stopping": sum(1 for c in copies if not c["moves"]),
        "other_parts": others,
    }


def _gpus_of(replica: dict[str, Any]) -> float:
    """The GPUs a copy's bundles ask for."""
    bundles = [b for b in replica.get("bundles") or [] if isinstance(b, dict)]
    return sum(_demand(b.get("resources")).get("GPU", 0.0) for b in bundles)


def copies_on(placement: dict[str, Any], target: str) -> list[dict[str, Any]]:
    """The GPU copies that still hold resources on Ray node *target*."""
    out = []
    for replica in placement.get("replicas") or []:
        if _gpus_of(replica) <= 0:
            continue
        bundles = [b for b in replica.get("bundles") or [] if isinstance(b, dict)]
        where = {str(b.get("node_id")) for b in bundles if b.get("node_id")}
        if replica.get("node_id"):
            where.add(str(replica["node_id"]))
        if target in where:
            out.append(replica)
    return out


def lower_first(
    placement: dict[str, Any], target: str, head: str | None, stuck: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """The copies in *stuck* whose models can take their lower count before Ray drains *target*.

    Serve starts a replacement for a copy on a draining machine as soon as
    it sees the drain, placed by the GPU share alone (:func:`_lower_counts`).
    A model whose count is lower before that asks for none. But then Serve,
    not the drain, picks which of its copies stop: in Ray Serve 2.58, the
    copies that do not run yet first, then by machine, the head last
    (``DefaultDeploymentScheduler._get_replicas_to_stop``). So a model goes
    first only where that order can pick nothing but its copies on
    *target*: every copy of it runs, and each one not on the head
    (*head*, a Ray node id) runs on *target* and is one of the copies the
    plan stops. On a cluster of a head and one other machine that is every
    model. Any other model is lowered right after Ray drains the machine.
    """
    if not head or head == target:
        return []
    names_by_app: dict[str, set[Any]] = {}
    for copy in stuck:
        names_by_app.setdefault(str(copy.get("app") or ""), set()).add(copy.get("actor_name"))
    copies = [r for r in placement.get("replicas") or [] if _gpus_of(r) > 0]
    out = []
    for app, names in sorted(names_by_app.items()):
        if not app or not all(names):
            continue
        its = [r for r in copies if str(r.get("app") or "") == app]
        if not its or any(r.get("state") != "RUNNING" or not r.get("node_id") for r in its):
            continue
        off_head = [r for r in its if str(r["node_id"]) != head]
        on_target = all(str(r["node_id"]) == target for r in off_head)
        if on_target and {r.get("actor_name") for r in off_head} == names:
            out.extend(c for c in stuck if str(c.get("app") or "") == app)
    return out


# ---------------------------------------------------------------------------
# Looking things up
# ---------------------------------------------------------------------------


def _fabric(environment: InferenceEnvironment) -> dict[str, Any]:
    return dict((environment.observed_status_json or {}).get("resolved_fabric") or {})


def _addresses(environment: InferenceEnvironment, node: InfraNode) -> set[str]:
    """The addresses Ray may know *node* by in *environment*: its binding, its host."""
    out = set()
    binding = (_fabric(environment).get("node_bindings") or {}).get(str(node.id)) or {}
    if binding.get("ip"):
        out.add(str(binding["ip"]).strip())
    host = str(node.host or "").strip()
    if host.startswith("host="):
        host = host[len("host="):]
    if host:
        out.add(host)
    return out


def ray_node_of(placement: dict[str, Any], addresses: set[str]) -> str | None:
    """The Ray node id of the machine known by *addresses*, among the live ones."""
    for node in placement.get("nodes") or []:
        if str(node.get("ip") or "").strip() in addresses and node.get("status") != "DEAD":
            return str(node.get("node_id"))
    return None


async def _cluster_of(session: AsyncSession, node_id: uuid.UUID) -> tuple[InferenceEnvironment, InferenceEnvironmentNode] | None:
    """The cluster *node_id* belongs to: the one meant to run, if several."""
    rows = list(
        (await session.execute(
            select(InferenceEnvironmentNode, InferenceEnvironment)
            .join(InferenceEnvironment, InferenceEnvironment.id == InferenceEnvironmentNode.environment_id)
            .where(InferenceEnvironmentNode.node_id == node_id)
        )).all()
    )
    if not rows:
        return None
    rows.sort(key=lambda r: r[1].desired_state != "running")
    member, environment = rows[0]
    return environment, member


async def _deployments_by_app(session: AsyncSession, environment: InferenceEnvironment) -> dict[str, dict[str, Any]]:
    from faden_backend.db.models.inference import ModelAvailability, ModelAvailabilityStatus  # noqa: PLC0415

    rows = list(
        (await session.execute(
            select(InferenceDeployment).where(InferenceDeployment.environment_id == environment.id)
        )).scalars().all()
    )
    out: dict[str, dict[str, Any]] = {}
    for row in rows:
        out[f"{APP_PREFIX}{row.id}"] = {
            "deployment_id": str(row.id),
            "name": row.name,
            "model_id": row.model_id,
            "memory_fraction": memory_fraction(row.spec_json if isinstance(row.spec_json, dict) else None),
        }
    # Which machines hold each model: a copy moved anywhere else could not
    # load (the runtime is offline). Only for models with availability
    # records -- one loading from the machines' own cache has none.
    model_ids = {info["model_id"] for info in out.values() if info.get("model_id")}
    if model_ids:
        ready = (
            await session.execute(
                select(ModelAvailability.model_id, ModelAvailability.node_id, ModelAvailability.status)
                .where(ModelAvailability.model_id.in_(model_ids))
            )
        ).all()
        by_model: dict[Any, dict[Any, str]] = {}
        for model_id, node_id, status in ready:
            by_model.setdefault(model_id, {})[node_id] = str(status)
        for info in out.values():
            records = by_model.get(info.get("model_id"))
            if records:
                info["ready_node_uuids"] = {
                    node for node, status in records.items() if status == ModelAvailabilityStatus.READY.value
                }
    return out


async def _ray_names(session: AsyncSession, environment: InferenceEnvironment, placement: dict[str, Any]) -> tuple[dict[str, str], dict[Any, str]]:
    """Ray node id -> machine name, and machine id -> Ray node id, for the cluster's members."""
    machines = await EnvironmentNodeDAO(session).machines(environment.id)
    names: dict[str, str] = {}
    ray_of: dict[Any, str] = {}
    for machine in machines:
        ray_id = ray_node_of(placement, _addresses(environment, machine))
        if ray_id:
            names[ray_id] = _name(machine)
            ray_of[machine.id] = ray_id
    return names, ray_of


async def _gpu_memory(session: AsyncSession, ray_of: dict[Any, str]) -> dict[str, dict[str, float]]:
    """Free and total GPU memory per Ray node, from each machine's last utilization report."""
    if not ray_of:
        return {}
    from faden_backend.db.dao.node_control_dao import NodeControlDAO  # noqa: PLC0415

    snapshots = await NodeControlDAO(session).latest_inventory_snapshots(node_ids=list(ray_of))
    out: dict[str, dict[str, float]] = {}
    for machine_id, ray_id in ray_of.items():
        snap = snapshots.get(machine_id)
        gpu = ((getattr(snap, "utilization_json", None) or {}).get("gpu") or {}) if snap is not None else {}
        free, total = gpu.get("free_vram_bytes"), gpu.get("total_vram_bytes")
        if isinstance(free, (int, float)) and isinstance(total, (int, float)) and total > 0:
            out[ray_id] = {"free": float(free), "total": float(total)}
    return out


def _client(gateway: Any) -> Any:
    from faden_backend.services.inference.drivers.ray.client import RayClusterClient  # noqa: PLC0415

    return RayClusterClient(gateway)


async def _placement(gateway: Any, environment: InferenceEnvironment, *, budget_sec: float = 90) -> dict[str, Any]:
    doc = await _client(gateway).describe_placement(head_node_id=environment.head_node_id, budget_sec=budget_sec)
    if doc is None:
        raise MembershipError(
            "The cluster's head did not say where the copies run in time. Try again in a minute.",
            status_code=503,
        )
    return doc


# ---------------------------------------------------------------------------
# Draining
# ---------------------------------------------------------------------------


def _refusal(
    node: InfraNode, environment: InferenceEnvironment, member: InferenceEnvironmentNode, *, running: bool,
) -> str | None:
    """Why *node* cannot be drained at all, whatever runs on it (``None``: it can)."""
    if (_drain_of(member) or {}).get("state") == "resuming":
        # A new drain would replace the record that gives the models their
        # counts back (``lowered``, :func:`_restore_counts`).
        return (
            f"{_name(node)} is still rejoining {environment.name} after its last drain. "
            "That starts by itself at the cluster's next health check. "
            "Try again once it is back."
        )
    if environment.head_node_id == node.id and running:
        return (
            f"{_name(node)} is the head of {environment.name}: the cluster cannot run without it. "
            "Stop the cluster instead, or drain the other machines."
        )
    return None


async def drain_plan(session: AsyncSession, gateway: Any, node_id: uuid.UUID) -> dict[str, Any]:
    """What draining *node_id* would do: which copies move where, which would stop, and why."""
    node = await session.get(InfraNode, node_id)
    if node is None:
        raise MembershipError("There is no such machine.", status_code=404)
    found = await _cluster_of(session, node_id)
    base: dict[str, Any] = {
        "node_id": str(node.id),
        "machine": _name(node),
        "draining": bool(node.draining),
        "in_cluster": found is not None,
        "copies": [],
        "moving": 0,
        "stopping": 0,
        "other_parts": 0,
        "can_drain": True,
        "reason": None,
    }
    if found is None:
        return base
    environment, member = found
    base.update({"environment_id": str(environment.id), "environment_name": environment.name})
    if _drain_of(member):
        base["drain"] = _drain_of(member)
    running = environment.desired_state == "running" and str(environment.status) in _UP
    base["cluster_running"] = running
    base["cluster_state"] = state = cluster_state(environment)
    refusal = _refusal(node, environment, member, running=running)
    if refusal:
        base.update(can_drain=False, reason=refusal)
        return base
    if not running:
        # Stopped, or never started: nothing runs on it through this cluster,
        # and draining only keeps new work off it. Meant to run and not ready
        # (starting, failed): Ray may still run copies on it, and nothing here
        # can say where they would go; off the record alone, they would run
        # on unseen.
        if state not in ("stopped", "pending"):
            base.update(can_drain=False, reason=(
                f"{environment.name} is {_STATE_WORDS.get(state, state)} right now. Drain or remove "
                f"{_name(node)} once the cluster is ready again, or stop the cluster first."
            ))
        return base
    head = await session.get(InfraNode, environment.head_node_id)
    old = [_name(n) for n in (node, head) if n is not None and not supported(n.capabilities_json)]
    if old:
        base.update(can_drain=False, reason=(
            "Draining needs agent 0.2.6 or later on this machine and on the cluster's head; update "
            + ", ".join(sorted(set(old))) + " (re-run the install line on it)."
        ))
        return base
    placement = await _placement(gateway, environment)
    names, ray_of = await _ray_names(session, environment, placement)
    target = ray_of.get(node.id)
    if target is None:
        # Not in Ray at all (not joined, or dropped out): nothing to move.
        base["ray_node_id"] = None
        return base
    deployments = await _deployments_by_app(session, environment)
    for info in deployments.values():
        uuids = info.pop("ready_node_uuids", None)
        if uuids is not None:
            info["ready_nodes"] = {ray_of[n] for n in uuids if n in ray_of}
    memory = await _gpu_memory(session, ray_of)
    base.update(plan_drain(placement, target, deployments=deployments, names=names, memory=memory))
    base["ray_node_id"] = target
    if placement.get("serve_running") and not placement.get("drain_patch_active") and base["copies"]:
        # Serve's controller started without the patch cannot see a drain, so
        # nothing would move. Restarting it to load the patch can lose copies on
        # the machines that stay: on a lab cluster on 23 Dec 2026 both copies
        # of the 27B were gone before the drain reached Ray.
        base.update(can_drain=False, reason=(
            f"Ray Serve on {environment.name} started before it could follow drains, so the copies on "
            f"{_name(node)} cannot move. Stop and start {environment.name} at a quiet time; its models "
            f"load again. Then drain {_name(node)}."
        ))
    return base


#: How a cluster that is meant to run but not ready reads in a plan's reason.
_STATE_WORDS = {"preparing": "starting", "failed": "failed", "running": "starting"}


def cluster_state(environment: InferenceEnvironment) -> str:
    """The cluster's state as a drain or removal plan names it.

    ``running`` (ready, or degraded and serving), ``stopped`` (meant to be
    stopped, or stopped), ``pending`` (meant to run, never started), else its
    status (``preparing``, ``failed``). A plan used to call every cluster that
    was not ready "stopped" -- also one running and checking a machine.
    """
    status = str(environment.status)
    if environment.desired_state != "running" or status == "stopped":
        return "stopped"
    if status in _UP:
        return "running"
    return status


def _drain_of(member: InferenceEnvironmentNode | None) -> dict[str, Any] | None:
    """The drain recorded on a membership row, if any."""
    return (member.observed_json or {}).get("drain") if member is not None else None


def drained_in_ray(member: InferenceEnvironmentNode | None) -> bool:
    """Whether Ray has drained *member* and its drain has not ended.

    Such a machine can leave Ray by itself once it runs nothing. That is the
    drain at work: the cluster's health check must not read it as a machine
    that dropped out, and must not join it again (``RayEnvironmentManager``).
    """
    return bool((_drain_of(member) or {}).get("ray_drained"))


def _set_drain(member: InferenceEnvironmentNode, entry: dict[str, Any] | None) -> None:
    observed = dict(member.observed_json or {})
    if entry is None:
        observed.pop("drain", None)
    else:
        observed["drain"] = entry
    member.observed_json = observed


async def _write_back(session: AsyncSession, member: InferenceEnvironmentNode, began_as: Any, entry: dict[str, Any] | None) -> None:
    """Store *entry* on *member*, unless the drain changed meanwhile (stopped from the console).

    Then what this pass did is kept, so that the stop undoes it: the counts
    it lowered (``lowered``), and Ray's drain of a machine the stop still
    saw as never drained (it then joins again: ``resuming``).
    """
    try:
        await session.refresh(member, ["observed_json"])
    except Exception:  # noqa: BLE001 - the row is gone: the machine left the cluster
        return
    current = _drain_of(member)
    if (current or {}).get("state") == began_as:
        _set_drain(member, entry)
        return
    done = {k: v for k, v in (entry or {}).items() if k in ("lowered", "ray_drained") and v}
    if not done:
        return
    if current is None:
        if not done.get("ray_drained"):
            # Counts lowered before Ray drained it (:func:`lower_first`), and
            # the drain stopped: they come back, and the machine stays in.
            await _restore_counts(session, member.environment_id, member.node_id, done)
            return
        if began_as in ("starting", "moving"):
            _set_drain(member, {**(entry or {}), "state": "resuming", "remove": False,
                                "message": "Rejoining the cluster."})
        return
    _set_drain(member, {**current, **done,
                        "lowered": {**(current.get("lowered") or {}), **(done.get("lowered") or {})}})


def _queue(session: AsyncSession, environment: InferenceEnvironment) -> None:
    from faden_backend.services.inference.service import _queue_for_reconcile  # noqa: PLC0415
    from faden_backend.services.inference.wakeup import wake_reconciler_after_commit  # noqa: PLC0415

    _queue_for_reconcile(environment)
    wake_reconciler_after_commit(session)


async def start_drain(
    session: AsyncSession,
    gateway: Any,
    node_id: uuid.UUID,
    *,
    stop_unmovable: bool = False,
    remove: bool = False,
) -> dict[str, Any]:
    """Drain *node_id*: no new work on it, its copies moved; with *remove*, out of the cluster after.

    Refused while a copy would stop and *stop_unmovable* was not given: the
    operator saw the plan and agreed first.
    """
    plan = await drain_plan(session, gateway, node_id)
    if not plan["can_drain"]:
        raise MembershipError(plan["reason"], plan=plan)
    if plan["stopping"] and not stop_unmovable:
        raise MembershipError(
            f"{plan['stopping']} model {'copy' if plan['stopping'] == 1 else 'copies'} on "
            f"{plan['machine']} cannot move and would stop. Confirm to drain anyway.",
            plan=plan,
        )
    node = await session.get(InfraNode, node_id)
    from faden_backend.db.dao.node_control_dao import NodeControlDAO  # noqa: PLC0415

    await NodeControlDAO(session).set_node_draining(node=node, enabled=True)
    if plan.get("cluster_running") and plan.get("ray_node_id"):
        environment, member = await _cluster_of(session, node_id)
        _set_drain(member, {
            "state": "starting",
            "ray_node_id": plan["ray_node_id"],
            "remove": remove,
            "stop_unmovable": stop_unmovable,
            "started_at": _now().isoformat(),
            "copies": plan["copies"],
            "left": len(plan["copies"]),
            "message": "Starting the drain.",
        })
        _queue(session, environment)
    elif remove and plan.get("in_cluster"):
        # Not in Ray (cluster stopped, or the machine never joined): leaving is
        # just the record.
        await _forget_member(session, uuid.UUID(plan["environment_id"]), node_id)
        await NodeControlDAO(session).set_node_draining(node=node, enabled=False)
    await session.flush()
    return await drain_plan(session, gateway, node_id) if not remove else plan


async def _no_system_update_under(session: AsyncSession, node: InfraNode) -> None:
    """A drain is not stopped under a system update: it was allowed because the machine was drained.

    One still queued for the machine is cancelled; one the machine has is waited for (409). Other
    starts wait on the machine anyway: it runs its changes one at a time (agent command_order).
    The queued rows are locked in the order dispatch locks them (``list_pending_commands``), so a
    dispatch at the same moment either sends the update first, and this sees it in flight, or
    waits and then finds it cancelled.
    """
    from faden_backend.db.dao.node_control_dao import NodeControlDAO  # noqa: PLC0415
    from faden_backend.db.models.node_control import (  # noqa: PLC0415
        InfraNodeCommand,
        NodeCommandStatus,
        NodeCommandType,
    )

    def updates(*states: NodeCommandStatus) -> Any:
        return select(InfraNodeCommand).where(
            InfraNodeCommand.node_id == node.id,
            InfraNodeCommand.command_type == NodeCommandType.APPLY_SYSTEM_UPDATES.value,
            InfraNodeCommand.status.in_([s.value for s in states]),
        ).order_by(InfraNodeCommand.issued_at.asc())

    queued = list((await session.execute(
        updates(NodeCommandStatus.QUEUED).with_for_update(),
    )).scalars().all())
    in_flight = (await session.execute(
        updates(NodeCommandStatus.DISPATCHED, NodeCommandStatus.ACKED, NodeCommandStatus.RUNNING).limit(1),
    )).scalars().first()
    if in_flight is not None:
        raise MembershipError(
            f"System updates are being installed on {_name(node)}, or it is rebooting after them. "
            "Stop the drain once they have finished.",
        )
    dao = NodeControlDAO(session)
    for command in queued:
        reason = "Cancelled: the machine's drain was stopped."
        await dao.set_command_status(command, status=NodeCommandStatus.CANCELED, error_message=reason)
        await dao.append_command_event(
            command_id=command.id, phase="canceled", message=reason, payload_json=None,
        )


async def stop_drain(session: AsyncSession, node_id: uuid.UUID) -> dict[str, Any]:
    """Stop draining *node_id*. In a running cluster it leaves Ray and joins again (Ray has no undo)."""
    node = await session.get(InfraNode, node_id)
    if node is None:
        raise MembershipError("There is no such machine.", status_code=404)
    from faden_backend.db.dao.node_control_dao import NodeControlDAO  # noqa: PLC0415

    await _no_system_update_under(session, node)
    await NodeControlDAO(session).set_node_draining(node=node, enabled=False)
    found = await _cluster_of(session, node_id)
    resuming = False
    if found is not None:
        environment, member = found
        entry = _drain_of(member)
        if entry is not None:
            if not entry.get("ray_drained"):
                # Never drained in Ray (not started yet, or it failed before):
                # rejoining would restart its copies. Only counts lowered
                # before the drain are given back (:func:`lower_first`).
                if entry.get("lowered"):
                    await _restore_counts(session, environment.id, node_id, entry)
                _set_drain(member, None)
            else:
                _set_drain(member, {**entry, "state": "resuming", "remove": False,
                                    "message": "Rejoining the cluster."})
                resuming = True
            _queue(session, environment)
    await session.flush()
    return {"node_id": str(node_id), "draining": False, "resuming": resuming}


async def advance(session: AsyncSession, gateway: Any, environment: InferenceEnvironment, *, manager: Any, ctx: dict[str, Any]) -> None:
    """Take every drain on *environment* one step further (from the cluster's health check).

    *manager* leaves and rejoins members (``RayEnvironmentManager``); *ctx*
    is what it needs for that (config, credential, head address).
    """
    members = [m for m in await EnvironmentNodeDAO(session).list_for_environment(environment.id) if _drain_of(m)]
    if not members:
        return
    client = _client(gateway)
    from faden_backend.services.inference.drivers.ray.client import RayCommandError  # noqa: PLC0415

    placement: dict[str, Any] | None = None
    for member in members:
        entry = dict(_drain_of(member) or {})
        node_id = member.node_id
        node_key = str(node_id)
        state = began_as = entry.get("state")
        tag = str(entry.get("started_at") or "")
        settled: set[str] = set()
        try:
            if state == "starting":
                done = await _drain_in_ray(session, client, environment, member, entry,
                                           key=f"membership:{environment.id}:{node_key}:{tag}")
                if done is None:
                    continue  # stopped from the console while a count went down: not drained, counts back
                settled = done
                state = "moving"
                placement = None  # read after the drain, not before
            if state == "moving":
                if placement is None:
                    placement = await client.describe_placement(head_node_id=environment.head_node_id, budget_sec=90)
                if placement is None:
                    continue
                left = copies_on(placement, str(entry.get("ray_node_id")))
                stuck_names = {c["actor_name"] for c in entry.get("copies") or [] if not c.get("moves")}
                stuck = [r for r in left if r.get("actor_name") in stuck_names]
                to_stop = [r["actor_name"] for r in stuck]
                if to_stop and entry.get("stop_unmovable"):
                    await _lower_counts(session, client, environment, entry,
                                        [r for r in stuck if str(r.get("app") or "") not in settled],
                                        key=f"membership:{environment.id}:{node_key}:{tag}", node_id=node_id)
                    await client.stop_replicas(
                        head_node_id=environment.head_node_id, actor_names=to_stop,
                        key=f"membership:{environment.id}:{node_key}:{tag}:stop:{len(to_stop)}",
                    )
                    left = [r for r in left if r.get("actor_name") not in set(to_stop)]
                entry["left"] = len(left)
                if not left:
                    entry.update(state="leaving" if entry.get("remove") else "drained", drained_at=_now().isoformat(),
                                 message="No copies left on this machine.")
                    state = entry["state"]
                else:
                    since = datetime.fromisoformat(entry.get("moving_since") or _now().isoformat())
                    waiting = ", ".join(sorted({str(r.get("app")) for r in left}))
                    entry["message"] = (
                        f"Still moving {len(left)} {'copy' if len(left) == 1 else 'copies'}."
                        if _now() - since < _STUCK_AFTER
                        else f"{len(left)} {'copy has' if len(left) == 1 else 'copies have'} not moved after "
                        f"{int(_STUCK_AFTER.total_seconds() // 60)} minutes: the replacement did not start "
                        f"({waiting}). See the deployment's errors, or stop the drain."
                    )
            if state == "leaving":
                await manager.leave_member(session, environment, node_id, gateway=gateway, tag=tag)
                await _forget_member(session, environment.id, node_id)
                node = await session.get(InfraNode, node_id)
                if node is not None:
                    from faden_backend.db.dao.node_control_dao import NodeControlDAO  # noqa: PLC0415

                    await NodeControlDAO(session).set_node_draining(node=node, enabled=False)
                entry = None
            elif state == "resuming":
                await manager.rejoin_member(session, environment, member, gateway=gateway, tag=tag, **ctx)
                await _restore_counts(session, environment.id, node_id, entry)
                entry = None
        except RayCommandError as exc:
            if not entry.get("ray_drained"):
                await _give_back(session, environment.id, node_id, entry)  # Ray refused: its copies serve on
            entry.update(state="failed" if state == "starting" else state, message=exc.detail)
        except Exception as exc:  # noqa: BLE001 - one drain must not stop the others or the health check
            log.warning("Drain of %s on %s: %s", node_key, environment.id, exc, exc_info=True)
            entry["message"] = str(exc)
        if state == "leaving" and entry is None:
            continue  # the membership row is gone with the machine
        await _write_back(session, member, began_as, entry)


async def _drain_in_ray(
    session: AsyncSession,
    client: Any,
    environment: InferenceEnvironment,
    member: InferenceEnvironmentNode,
    entry: dict[str, Any],
    *,
    key: str,
) -> set[str] | None:
    """Have Ray drain *member*'s machine (*entry*); the models of the copies that stop take lower counts.

    Serve starts a replacement for every copy on a draining machine. A model
    lowered before Ray drains the machine asks for none; one where Serve
    could then stop a copy elsewhere is lowered right after, without waiting
    for a placement read (:func:`lower_first`). When the drain was stopped
    while they went down, they come back, nothing is drained and ``None``
    is returned; when Ray refuses the drain, :func:`advance` gives them
    back. Otherwise the models done with for this pass (:func:`_lower_counts`).
    """
    node_id = member.node_id
    stuck = _stuck_in_plan(entry)
    settled: set[str] = set()
    if stuck:
        before = await client.describe_placement(head_node_id=environment.head_node_id, budget_sec=90)
        first = []
        if before is not None:
            head = await _head_in_ray(session, environment, before)
            first = lower_first(before, str(entry.get("ray_node_id")), head, stuck)
        if first:
            settled = await _lower_counts(session, client, environment, entry, first,
                                          key=key, node_id=node_id)
            if not await _still_starting(session, member, entry):
                await _give_back(session, environment.id, node_id, entry)
                return None
    # Never ENABLE_SERVE_DRAIN here: it restarts Serve's controller when it
    # runs without the patch (see drain_plan).
    await client.drain_node(node_id=node_id, key=f"{key}:drain")
    # From here Ray has drained it: only leaving and joining again undoes that.
    entry.update(state="moving", ray_drained=True, moving_since=_now().isoformat(),
                 message="Moving the copies to the other machines.")
    rest = [c for c in stuck if str(c.get("app") or "") not in settled]
    if rest:
        settled |= await _lower_counts(session, client, environment, entry, rest, key=key, node_id=node_id)
    return settled


async def _still_starting(
    session: AsyncSession, member: InferenceEnvironmentNode, entry: dict[str, Any],
) -> bool:
    """Whether *entry* is still the drain stored on *member*, not in Ray yet and not stopped meanwhile."""
    try:
        await session.refresh(member, ["observed_json"])
    except Exception:  # noqa: BLE001 - the row is gone: the machine left the cluster
        return False
    current = _drain_of(member) or {}
    return current.get("state") == "starting" and current.get("started_at") == entry.get("started_at")


async def _give_back(
    session: AsyncSession, environment_id: uuid.UUID, node_id: uuid.UUID, entry: dict[str, Any],
) -> None:
    """Put back the counts this drain lowered before Ray drained the machine (:func:`_restore_counts`)."""
    if entry.get("lowered"):
        await _restore_counts(session, environment_id, node_id, entry)
        entry.pop("lowered")


async def _lower_counts(
    session: AsyncSession,
    client: Any,
    environment: InferenceEnvironment,
    entry: dict[str, Any],
    stuck: list[dict[str, Any]],
    *,
    key: str,
    node_id: uuid.UUID,
) -> set[str]:
    """Take the copies that cannot move off their models' counts, so Serve starts no replacement.

    Serve starts a replacement elsewhere for every copy on a draining
    machine -- also one the plan says stops -- and places it by the GPU
    share alone, not by memory (Ray Serve 2.58
    ``migrate_replicas_on_draining_nodes``). On a GB10's unified memory
    such a start can push out the copies serving on the machine it lands
    on. With its count lower by its copies stuck here, a model asks for no
    replacement: Serve stops the copy here itself, and any replacement it
    began. A model with every copy here stops (scaled to none, then desired
    stopped). Lowered before Ray drains the machine where Serve's own pick
    of the copies to stop can only be these (:func:`lower_first`): no
    replacement starts at all. Every other model right after the drain:
    Serve may start one for the few seconds the scale takes.

    Once per model and drain (``entry["lowered"]``, which stopping the
    drain reads to put the counts back: :func:`_restore_counts`); after a
    removal they stay lower. A model that cannot change its count in place
    -- autoscaled, deployed without Ray's external scaler, an agent without
    the command -- keeps it, and only its copies are stopped by name.

    Returns the models done with for this pass: lowered, unable to change
    their count in place, or changed from the console meanwhile. A model
    whose scale failed is not among them: it may be tried again.
    """
    from faden_backend.services.inference.wakeup import wake_reconciler_after_commit  # noqa: PLC0415

    lowered = dict(entry.get("lowered") or {})
    by_app = _stuck_by_app(stuck, lowered)
    settled: set[str] = set()
    if not by_app:
        return settled
    runtime = await _runtime_bundle(session, environment)
    for app, count in sorted(by_app.items()):
        deployment = await _scalable(session, environment, app)
        if deployment is None:
            settled.add(app)
            continue
        spec = dict(deployment.spec_json or {})
        scale = dict(spec.get("scale") or {})
        before = int(scale.get("replicas") or 1)
        after = max(before - count, 0)
        await session.flush()
        generation = deployment.generation
        try:
            # SCALE_SERVE_APP runs in the cluster's runtime container, named
            # by the bundle; without it the agent answers ``no_container``.
            result = await client.scale_serve_app(
                head_node_id=environment.head_node_id, app_name=app, replicas=after,
                idem_prefix=f"{key}:scale:{app}:{after}", runtime_bundle=runtime,
            )
        except Exception as exc:  # the copies are still stopped by name
            log.info("Drain: could not lower %s to %d copies (%s)", app, after, exc)
            continue
        if not result.get("scaled"):
            log.info("Drain: could not lower %s to %d copies (%s)", app, after, result.get("reason"))
            continue
        await session.refresh(deployment)
        settled.add(app)
        if deployment.generation != generation:
            # Changed from the console while Serve scaled: that change wins
            # (the deployment reconciler applies it), and none is recorded.
            continue
        if after >= 1:
            spec["scale"] = {**scale, "replicas": after}
            deployment.spec_json = spec
        else:
            deployment.desired_state = DeploymentDesiredState.STOPPED.value
            deployment.phase = DeploymentPhase.STOPPING.value
            deployment.phase_message = "Stopped by a drain: its copies could not move."
        deployment.generation += 1
        if after >= 1:
            # Serve already runs *after* copies: the reconciler applies this
            # generation without asking Serve for the same count again
            # (``RayDeploymentManager._scale``).
            observed = dict(deployment.observed_status_json or {})
            observed["last_scale"] = {
                "replicas": after, "at": _now().isoformat(), "generation": deployment.generation,
            }
            deployment.observed_status_json = observed
        record: dict[str, Any] = {"deployment_id": str(deployment.id), "replicas": before, "to": after}
        if after >= 1:
            await _shift_others(session, environment.id, node_id, app=app, old=before, new=after,
                                generation=deployment.generation)
        else:
            # Started again only while nobody changed it since (:func:`_restore_counts`).
            record["generation"] = deployment.generation
        lowered[app] = record
        wake_reconciler_after_commit(session)
    if lowered:
        entry["lowered"] = lowered
    return settled


def _stuck_in_plan(entry: dict[str, Any]) -> list[dict[str, Any]]:
    """The copies the drain's plan said cannot move, once the operator agreed that they stop."""
    if not entry.get("stop_unmovable"):
        return []
    return [c for c in entry.get("copies") or [] if not c.get("moves") and c.get("actor_name")]


async def _head_in_ray(
    session: AsyncSession, environment: InferenceEnvironment, placement: dict[str, Any],
) -> str | None:
    """The Ray node id of the cluster's head in *placement*."""
    head = await session.get(InfraNode, environment.head_node_id) if environment.head_node_id else None
    return ray_node_of(placement, _addresses(environment, head)) if head is not None else None


def _stuck_by_app(stuck: list[dict[str, Any]], lowered: dict[str, Any]) -> dict[str, int]:
    """How many of *stuck* each model has, for the models this drain has not lowered yet."""
    by_app: dict[str, int] = {}
    for replica in stuck:
        app = str(replica.get("app") or "")
        if app.startswith(APP_PREFIX) and app not in lowered:
            by_app[app] = by_app.get(app, 0) + 1
    return by_app


async def _scalable(
    session: AsyncSession, environment: InferenceEnvironment, app: str,
) -> InferenceDeployment | None:
    """The deployment behind *app* on *environment*, if Serve can change its count in place.

    And if the deployment reconciler will follow the new count in place: it
    deploys again, every copy restarted, a deployment that failed or one
    without the shape of what it last applied (``applied_shape_hash``).
    """
    try:
        deployment = await session.get(InferenceDeployment, uuid.UUID(app.removeprefix(APP_PREFIX)))
    except ValueError:
        return None
    if deployment is None or deployment.environment_id != environment.id:
        return None
    if deployment.desired_state != DeploymentDesiredState.ACTIVE.value:
        return None  # stopped or deleted meanwhile: its copies are going anyway
    if ((deployment.spec_json or {}).get("scale") or {}).get("autoscale"):
        return None
    # The same apply writes both: the agent's report (``last_run``) and the
    # shape a new count is compared with (``RayDeploymentManager._apply``).
    observed = deployment.observed_status_json or {}
    if deployment.phase == DeploymentPhase.FAILED.value or not observed.get("applied_shape_hash"):
        return None
    run = observed.get("last_run")
    return deployment if isinstance(run, dict) and run.get("external_scaler") else None


async def _restore_counts(
    session: AsyncSession, environment_id: uuid.UUID, node_id: uuid.UUID, entry: dict[str, Any],
) -> None:
    """Give the models a drain lowered their counts back (see :func:`_lower_counts`).

    Not a count changed since: the operator's own change stays. A model the
    drain stopped starts again only while it is as the drain left it (its
    generation): one the operator changed or stopped since stays as it is.
    """
    from faden_backend.services.inference.wakeup import wake_reconciler_after_commit  # noqa: PLC0415

    for app, change in (entry.get("lowered") or {}).items():
        try:
            deployment = await session.get(InferenceDeployment, uuid.UUID(str(change.get("deployment_id"))))
        except ValueError:
            continue
        if deployment is None or deployment.desired_state == DeploymentDesiredState.DELETED.value:
            continue
        spec = dict(deployment.spec_json or {})
        scale = dict(spec.get("scale") or {})
        after = int(change.get("to") or 0)
        if after >= 1:
            if scale.get("autoscale") or int(scale.get("replicas") or 1) != after:
                continue
            back = int(change.get("replicas") or after)
            spec["scale"] = {**scale, "replicas": back}
            deployment.spec_json = spec
            deployment.generation += 1
            await _shift_others(session, environment_id, node_id, app=app, old=after, new=back,
                                generation=deployment.generation)
        elif (
            deployment.desired_state == DeploymentDesiredState.STOPPED.value
            and change.get("generation") == deployment.generation
        ):
            deployment.desired_state = DeploymentDesiredState.ACTIVE.value
            deployment.generation += 1
        else:
            continue
        wake_reconciler_after_commit(session)


async def _shift_others(
    session: AsyncSession,
    environment_id: uuid.UUID,
    node_id: uuid.UUID,
    *,
    app: str,
    old: int,
    new: int,
    generation: int,
) -> None:
    """Keep the other drains' records of *app* in step with a count a drain changed from *old* to *new*.

    Each record then gives back only its own copies: machines X and Y each
    took one copy off a model of three; stopping X brings it to two, then
    stopping Y to three, in either order. A record of a model a drain
    stopped follows the change to *generation* (one step). A record that no
    longer matches (changed from the console) is left as it is: it gives
    nothing back.
    """
    shifted_any = False
    for other in await EnvironmentNodeDAO(session).list_for_environment(environment_id):
        drain = _drain_of(other)
        record = ((drain or {}).get("lowered") or {}).get(app)
        if other.node_id == node_id or not drain or not record:
            continue
        to = int(record.get("to") or 0)
        if to >= 1 and to == old:
            shifted = {**record, "to": new, "replicas": int(record.get("replicas") or 0) + new - old}
        elif to == 0 and record.get("generation") == generation - 1:
            shifted = {**record, "generation": generation}
        else:
            continue
        _set_drain(other, {**drain, "lowered": {**drain["lowered"], app: shifted}})
        shifted_any = True
    if shifted_any:
        await session.flush()  # a later refresh of those rows (``_write_back``) reads them back


async def _runtime_bundle(session: AsyncSession, environment: InferenceEnvironment) -> dict[str, Any] | None:
    """The head's runtime container, which SCALE_SERVE_APP names (``None``: Ray on the host, or not known).

    Without it the agent answers ``no_container``, and the copies are only
    stopped by name: a failed lookup must not keep them from that.
    """
    from faden_backend.services.inference.bundles import runtime_bundle_payload_for  # noqa: PLC0415

    try:
        return await runtime_bundle_payload_for(
            session, environment.head_node_id, environment=environment, driver="ray",
        )
    except Exception as exc:  # logged; the copies are still stopped by name
        log.info("Drain: no runtime container for %s (%s)", environment.id, exc)
        return None


async def _forget_member(session: AsyncSession, environment_id: uuid.UUID, node_id: uuid.UUID) -> None:
    """Remove *node_id* from the cluster's record: its membership and its network binding."""
    await EnvironmentNodeDAO(session).remove_node(environment_id, node_id)
    environment = await session.get(InferenceEnvironment, environment_id)
    if environment is None:
        return
    observed = dict(environment.observed_status_json or {})
    for key in ("resolved_fabric", "network"):
        section = dict(observed.get(key) or {})
        bindings = dict(section.get("node_bindings") or {})
        if bindings.pop(str(node_id), None) is not None:
            section["node_bindings"] = bindings
            observed[key] = section
    environment.observed_status_json = observed


# ---------------------------------------------------------------------------
# Adding and removing machines
# ---------------------------------------------------------------------------


def _fabric_entry(node: InfraNode, cidr: str | None) -> dict[str, Any] | None:
    """*node*'s usable address on network *cidr*, from its inventory."""
    from faden_backend.services.inference.planner import _fabric_is_usable  # noqa: PLC0415

    if not cidr:
        return None
    for fabric in ((node.capabilities_json or {}).get("network") or {}).get("fabrics") or []:
        if fabric.get("cidr") == cidr and fabric.get("ip") and _fabric_is_usable(fabric)[0]:
            return fabric
    return None


async def candidates(session: AsyncSession, environment_id: uuid.UUID) -> dict[str, Any]:
    """The machines that could join this cluster, and why the others cannot."""
    environment = await session.get(InferenceEnvironment, environment_id)
    if environment is None:
        raise MembershipError("There is no such cluster.", status_code=404)
    member_ids = {m.node_id for m in await EnvironmentNodeDAO(session).list_for_environment(environment.id)}
    other = {
        row.node_id: name
        for row, name in (
            await session.execute(
                select(InferenceEnvironmentNode, InferenceEnvironment.name)
                .join(InferenceEnvironment, InferenceEnvironment.id == InferenceEnvironmentNode.environment_id)
                .where(InferenceEnvironmentNode.environment_id != environment.id)
            )
        ).all()
    }
    cidr = _fabric(environment).get("cidr")
    from faden_backend.services.inference import ray_tls  # noqa: PLC0415
    from faden_backend.services.inference.drivers.ray.schemas import RayEnvironmentConfig  # noqa: PLC0415

    tls = RayEnvironmentConfig.model_validate(environment.config_json or {}).ray_tls
    head = await session.get(InfraNode, environment.head_node_id) if environment.head_node_id else None
    out = []
    for node in (await session.execute(select(InfraNode).order_by(InfraNode.agent_id))).scalars():
        if node.id in member_ids:
            continue
        reasons: list[str] = []
        warnings: list[str] = []
        if str(node.status or "").lower() == "offline":
            reasons.append("It is offline.")
        if node.maintenance_mode:
            reasons.append("It is in maintenance.")
        if node.draining:
            reasons.append("It is being drained.")
        if node.id in other:
            reasons.append(f"It belongs to the cluster {other[node.id]}; remove it there first.")
        if cidr and _fabric_entry(node, cidr) is None:
            reasons.append(f"It has no address on the cluster's network ({cidr}).")
        if tls:
            problem = await ray_tls.member_refusal(session, environment, node)
            if problem:
                reasons.append(problem)
        arch = (node.capabilities_json or {}).get("machine")
        head_arch = (head.capabilities_json or {}).get("machine") if head else None
        if arch and head_arch and arch != head_arch:
            warnings.append(
                f"It is {arch}, the head is {head_arch}: it runs another runtime image, so no copy of a model "
                "may span both kinds of machine."
            )
        try:
            gpus = int((node.capabilities_json or {}).get("gpu_count") or 0)
        except (TypeError, ValueError):
            gpus = 0
        out.append({
            "node_id": str(node.id),
            "machine": _name(node),
            "host": node.host,
            "gpus": gpus,
            "can_add": not reasons,
            "reasons": reasons,
            "warnings": warnings,
        })
    running = environment.desired_state == "running" and str(environment.status) in _UP
    return {"environment_id": str(environment.id), "cluster_running": running, "network": cidr, "machines": out}


async def add_members(session: AsyncSession, gateway: Any, environment_id: uuid.UUID, node_ids: list[uuid.UUID]) -> dict[str, Any]:
    """Add machines to a running cluster: checked, bound to its network, then joined by the reconciler."""
    from faden_backend.services.inference.planner import (  # noqa: PLC0415
        FabricCandidate,
        MultiNodeFabricPlanner,
        NodeFabricBinding,
    )
    from faden_backend.services.inference.service import EnvironmentService  # noqa: PLC0415

    environment = await session.get(InferenceEnvironment, environment_id)
    if environment is None:
        raise MembershipError("There is no such cluster.", status_code=404)
    if not node_ids:
        raise MembershipError("Pick at least one machine.", status_code=422)
    listed = {m["node_id"]: m for m in (await candidates(session, environment_id))["machines"]}
    refused = [
        f"{listed[str(n)]['machine'] if str(n) in listed else n}: {' '.join(listed[str(n)]['reasons']) if str(n) in listed else 'already a member, or unknown.'}"
        for n in node_ids
        if str(n) not in listed or not listed[str(n)]["can_add"]
    ]
    if refused:
        raise MembershipError("These machines cannot join: " + " ".join(refused))

    fabric = _fabric(environment)
    bindings = dict(fabric.get("node_bindings") or {})
    new_bindings: dict[str, dict[str, Any]] = {}
    if fabric.get("cidr"):
        head_binding = bindings.get(str(environment.head_node_id))
        for node_id in node_ids:
            node = await session.get(InfraNode, node_id)
            entry = _fabric_entry(node, fabric["cidr"])
            binding = NodeFabricBinding(
                node_id=str(node.id),
                interface=entry.get("interface", ""),
                ip=entry.get("ip", ""),
                netmask=entry.get("netmask"),
                speed_gbps=float(entry.get("speed_gbps") or 1.0),
                speed_mbps=entry.get("speed_mbps"),
                link_type=str(entry.get("link_type") or "ethernet").lower(),
                rdma_device=entry.get("rdma_device"),
                pci_address=entry.get("pci_address"),
                mtu=int(entry.get("mtu") or 1500),
                is_up=bool(entry.get("is_up", True)),
            )
            if head_binding and gateway is not None:
                # The same challenge the cluster passed when it was planned:
                # the new machine must reach the head on this network.
                probe = await MultiNodeFabricPlanner(session, gateway=gateway)._probe_candidate(FabricCandidate(
                    candidate_id=f"join-{environment.id}-{node.id}",
                    fabric_type=str(fabric.get("fabric_type") or "ethernet"),
                    cidr=str(fabric["cidr"]),
                    speed_gbps=float(fabric.get("speed_gbps") or 1.0),
                    mtu=int(fabric.get("mtu") or 1500),
                    is_management=bool(fabric.get("is_management")),
                    score=0,
                    node_bindings={
                        str(environment.head_node_id): NodeFabricBinding(**head_binding),
                        str(node.id): binding,
                    },
                ))
                if probe.reachable is not True:
                    raise MembershipError(
                        f"{_name(node)} could not reach the cluster's head on {fabric['cidr']}: {probe.detail}"
                    )
            new_bindings[str(node.id)] = binding.model_dump()

    service = EnvironmentService(session)
    for node_id in node_ids:
        await service.add_node(environment.id, node_id, "worker")
        if str(node_id) in new_bindings:
            # Kept on the membership row too: the cluster's observed state can
            # lose it to a reconcile pass under way (``_restore_bindings``).
            member = next(m for m in await EnvironmentNodeDAO(session).list_for_node(node_id)
                          if m.environment_id == environment.id)
            member.observed_json = {**dict(member.observed_json or {}), "binding": new_bindings[str(node_id)]}
    if new_bindings:
        observed = dict(environment.observed_status_json or {})
        for key in ("resolved_fabric", "network"):
            section = dict(observed.get(key) or {})
            section["node_bindings"] = {**dict(section.get("node_bindings") or {}), **new_bindings}
            observed[key] = section
        environment.observed_status_json = observed
    # A new generation: the reconciler runs the start sequence again, which
    # leaves every member already up as it is and brings the new ones up.
    environment.generation += 1
    from faden_backend.services.inference.wakeup import wake_reconciler_after_commit  # noqa: PLC0415

    wake_reconciler_after_commit(session)
    await session.flush()
    return {"environment_id": str(environment.id), "added": [str(n) for n in node_ids]}


async def removal_plan(session: AsyncSession, gateway: Any, environment_id: uuid.UUID, node_id: uuid.UUID) -> dict[str, Any]:
    """What removing *node_id* from the cluster would do: the drain plan, for this cluster."""
    members = await EnvironmentNodeDAO(session).list_for_environment(environment_id)
    if not any(m.node_id == node_id for m in members):
        raise MembershipError("That machine is not in this cluster.", status_code=404)
    plan = await drain_plan(session, gateway, node_id)
    if plan.get("environment_id") != str(environment_id):
        raise MembershipError("That machine is in another cluster that is meant to run.", status_code=409)
    environment = await session.get(InferenceEnvironment, environment_id)
    if environment.head_node_id == node_id:
        idle = plan.get("cluster_state") in ("stopped", "pending")
        plan.update(can_drain=idle, reason=None if idle else (
            f"{plan['machine']} is the cluster's head. Stop the cluster first to remove it."
            if plan.get("cluster_running") else plan.get("reason")
        ))
    return plan


async def remove_member(
    session: AsyncSession, gateway: Any, environment_id: uuid.UUID, node_id: uuid.UUID, *, stop_unmovable: bool = False,
) -> dict[str, Any]:
    """Take *node_id* out of the cluster: drained first if the cluster runs, then out of Ray, then off the record."""
    plan = await removal_plan(session, gateway, environment_id, node_id)
    if not plan["can_drain"]:
        raise MembershipError(plan["reason"], plan=plan)
    environment = await session.get(InferenceEnvironment, environment_id)
    if not plan.get("cluster_running"):
        if environment.head_node_id == node_id:
            environment.head_node_id = None
        await _forget_member(session, environment_id, node_id)
        await session.flush()
        return {"removed": True, "pending": False}
    await start_drain(session, gateway, node_id, stop_unmovable=stop_unmovable, remove=True)
    return {"removed": False, "pending": True}
