"""How much of the server's host's accelerator memory a cluster's models may take together.

vLLM sizes each copy by its share of an accelerator's memory
(``gpu_memory_utilization``), and nothing stops several copies on one
machine from asking for more than the machine has. On a GPU without memory of
its own (a DGX Spark's), the models also take the memory the rest of the
machine runs in, the Fadenstack server's stack included when it is the
server's host.

Only the machine that also runs the Fadenstack server carries a cap: the
share of each of its accelerators' memory the cluster's models may take
together. ``server_host_machine`` in the cluster's config names it. Its cap is
the share ``faden tune`` keeps for models on that host
(``FADEN_TUNE_MODEL_RESERVE_PCT`` in the install's ``.env``, which the backend
reads as ``model_reserve_pct``). The check reads it each time, so a later
``faden tune --model-reserve-pct`` holds once the backend runs with the new
``.env``; no share is copied into the cluster. Caps for other machines are not
offered: a stored share per machine would need a move to bytes later.

Without an operator's pick, the server's machine is the one that joined with a
token made for the server's own host (``server_machine``): ``faden deploy
--local-node`` asks for such a token on that host, so a fresh one-box install
needs no step in the console. An operator who unticks it in the console stores
an empty pick (``server_host_machine: ""``), and no machine is checked.

A new deployment whose copies take whole accelerators and that asks for no
share of their memory gets the room its capped machine has left, at most the
compiler's default (``fill_default_share``). Without that, the default of 0.80
does not fit beside the server on the server's own host. A copy of one
accelerator then also asks Ray for that share of it, not the whole
accelerator: the other models' shares already hold part of it, so Ray would
never place a whole one, and the copy would wait to start for good. The
console's form reads the same room (``room_beside_server``) to show what a new
model gets there.

Other machines, and the server's host while ``faden tune`` keeps no share
there, are not checked. The check runs when a deployment is
created, when its spec changes and when it is started again, and refuses only a
change that adds load to a capped machine: lowering a share or the copies on a
machine that is over its cap passes.

Where a deployment's copies land is known when they are pinned to a machine
(``resources.replica.machine``), or when only one machine of the cluster runs
models: a cluster of one machine, or two machines with the head's accelerator
kept out of Ray (``head_runs_models``). Copies Ray places freely among several
machines are not counted against any one of them.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from faden_backend.db.dao.inference_dao import DeploymentDAO, EnvironmentNodeDAO
from faden_backend.db.models.inference import DeploymentDesiredState, InferenceEnvironment
from faden_backend.db.models.node_control import InfraNode
from faden_backend.services.inference.contracts import AdmissionRefused
from faden_backend.services.inference.drivers.ray.compiler import DEFAULT_GPU_MEMORY_UTILIZATION
from faden_backend.services.inference.drivers.ray.schemas import RayEnvironmentConfig
from faden_backend.services.nodes.this_host import MARK
from faden_backend.settings import settings

#: The least share a filled-in default may be. With less room left, nothing is
#: filled in and the check refuses the deployment with its own sentence.
MIN_DEFAULT_SHARE = 0.10

#: Rounding slack: shares are typed with two decimals.
_EPSILON = 1e-6


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def copy_load(spec: dict[str, Any]) -> float:
    """One copy's memory, in accelerators' worth of memory (0.45 is 45 % of one).

    As the compiler sizes it (``compiler._engine_kwargs``): a copy that shares
    an accelerator takes its share, or less when the engine asks for less; a
    copy with whole accelerators takes ``gpu_memory_utilization`` of each.
    """
    replica = ((spec.get("resources") or {}).get("replica") or {})
    asked = _number(((spec.get("engine") or {}).get("config") or {}).get("gpu_memory_utilization"))
    asked = asked if asked is not None and asked > 0 else None
    gpus = _number(replica.get("gpus"))
    if gpus is not None and 0 < gpus < 1:
        return min(asked, gpus) if asked is not None else gpus
    if gpus is None:
        topology = spec.get("topology") or {}
        gpus = float((topology.get("tensor_parallel_size") or 1) * (topology.get("pipeline_parallel_size") or 1))
    return gpus * (asked if asked is not None else DEFAULT_GPU_MEMORY_UTILIZATION)


def _accelerators_per_copy(spec: dict[str, Any]) -> float:
    """How many accelerators one copy takes, as ``copy_load`` counts them."""
    gpus = _number(((spec.get("resources") or {}).get("replica") or {}).get("gpus"))
    if gpus is not None:
        return gpus
    topology = spec.get("topology") or {}
    return float((topology.get("tensor_parallel_size") or 1) * (topology.get("pipeline_parallel_size") or 1))


def copy_count(spec: dict[str, Any], desired_state: str | None) -> int:
    """How many copies the deployment may run at most: none while stopped."""
    if (desired_state or DeploymentDesiredState.ACTIVE.value) != DeploymentDesiredState.ACTIVE.value:
        return 0
    scale = spec.get("scale") or {}
    autoscale = scale.get("autoscale") or {}
    if autoscale:
        return int(autoscale.get("max_replicas") or 0)
    return int(scale.get("replicas") or 1)


def _names(node: InfraNode) -> set[str]:
    """The names a pin may use for *node*: its id, agent name or host."""
    names = {str(node.id), str(node.agent_id or ""), str(node.host or "").removeprefix("host=")}
    return {n.strip().lower() for n in names if n.strip()}


def machine_named(machines: list[InfraNode], pin: str) -> InfraNode | None:
    """The machine a pin names, by id, agent name or host."""
    wanted = pin.strip().lower()
    return next((node for node in machines if wanted in _names(node)), None)


def landing_machine(
    spec: dict[str, Any], machines: list[InfraNode], config: RayEnvironmentConfig, head_id: Any,
) -> InfraNode | None:
    """The one machine every copy of *spec* lands on, or None when Ray chooses among several."""
    pin = str((((spec.get("resources") or {}).get("replica") or {}).get("machine")) or "").strip()
    if pin:
        return machine_named(machines, pin)
    runs_models = [m for m in machines if config.head_runs_models or str(m.id) != str(head_id)]
    return runs_models[0] if len(runs_models) == 1 else None


def server_machine(machines: list[InfraNode], config: RayEnvironmentConfig) -> InfraNode | None:
    """The machine of the cluster that also runs the Fadenstack server, or None.

    The operator's pick (``server_host_machine``) wins, and an empty one
    picks none. Without one, it is the one machine that joined with a token
    made for the server's own host: the mark in ``labels_json``
    (``nodes.this_host.MARK``), which only the server writes, at a join with a
    token an administrator's session asked for. Not what a machine reports
    about itself. None when no machine of the cluster carries the mark, or
    more than one does.
    """
    if config.server_host_machine is not None:
        return next((m for m in machines if str(m.id) == config.server_host_machine), None)
    marked = [m for m in machines if (m.labels_json or {}).get(MARK) is True]
    return marked[0] if len(marked) == 1 else None


def with_server_machine(config: RayEnvironmentConfig, machines: list[InfraNode]) -> RayEnvironmentConfig:
    """*config* with the server's machine in it while the operator has stored no pick (``server_machine``).

    Read on every check and never stored, so the operator's later pick wins.
    An empty pick stays empty: the operator unticked the machine, and no
    machine is checked.
    """
    if config.server_host_machine is not None:
        return config
    found = server_machine(machines, config)
    return config if found is None else config.model_copy(update={"server_host_machine": str(found.id)})


def cap_of(node: InfraNode, config: RayEnvironmentConfig) -> tuple[float, str] | None:
    """The machine's cap (a share of each accelerator's memory) and where it comes from, or None.

    Only the server's host has one, and only while ``faden tune`` keeps a share for models there.
    """
    reserve = min(1.0, max(0.0, float(settings.model_reserve_pct or 0)))
    if config.server_host_machine and str(config.server_host_machine) == str(node.id) and reserve > 0:
        return reserve, "the share faden tune keeps for models on the server's host"
    return None


@dataclass(frozen=True)
class _Load:
    machine: InfraNode
    load: float


def _load_of(
    this: dict[str, Any],
    state: str | None,
    *,
    machines: list[InfraNode],
    config: RayEnvironmentConfig,
    head_id: Any,
) -> _Load | None:
    node = landing_machine(this, machines, config, head_id)
    if node is None:
        return None
    return _Load(node, copy_count(this, state) * copy_load(this))


async def _used_by_others(
    session: AsyncSession,
    environment: InferenceEnvironment,
    machine: InfraNode,
    *,
    machines: list[InfraNode],
    config: RayEnvironmentConfig,
    deployment_id: uuid.UUID | None,
) -> float:
    """What the cluster's other deployments take on *machine*, in accelerators' worth of memory."""
    used = 0.0
    for other in await DeploymentDAO(session).list_all(environment_id=environment.id):
        if deployment_id is not None and other.id == deployment_id:
            continue
        theirs = _load_of(
            dict(other.spec_json or {}), other.desired_state,
            machines=machines, config=config, head_id=environment.head_node_id,
        )
        if theirs is not None and str(theirs.machine.id) == str(machine.id):
            used += theirs.load
    return used


def _asks_for_no_share(spec: dict[str, Any]) -> bool:
    """Whether *spec*'s copies take whole accelerators and name no share of their memory."""
    engine = spec.get("engine")
    engine_config = engine.get("config") if isinstance(engine, dict) else None
    if isinstance(engine_config, dict) and "gpu_memory_utilization" in engine_config:
        return False
    return _accelerators_per_copy(spec) >= 1


def _write_share(spec: dict[str, Any], share: float) -> None:
    if not isinstance(spec.get("engine"), dict):
        spec["engine"] = {}
    if not isinstance(spec["engine"].get("config"), dict):
        spec["engine"]["config"] = {}
    spec["engine"]["config"]["gpu_memory_utilization"] = share


def _write_gpus(spec: dict[str, Any], share: float) -> None:
    """Let each copy ask Ray for *share* of one accelerator (``resources.replica.gpus``)."""
    if not isinstance(spec.get("resources"), dict):
        spec["resources"] = {}
    if not isinstance(spec["resources"].get("replica"), dict):
        spec["resources"]["replica"] = {}
    spec["resources"]["replica"]["gpus"] = share


async def _room_left(
    session: AsyncSession,
    environment: InferenceEnvironment,
    node: InfraNode,
    cap: float,
    *,
    machines: list[InfraNode],
    config: RayEnvironmentConfig,
) -> float:
    """What *node*'s cap leaves after the cluster's models there, in accelerators' worth of memory."""
    accelerators = max(1, int((node.capabilities_json or {}).get("gpu_count") or 0))
    used = await _used_by_others(
        session, environment, node, machines=machines, config=config, deployment_id=None,
    )
    return cap * accelerators - used


async def fill_default_share(
    session: AsyncSession, environment: InferenceEnvironment, spec: dict[str, Any],
) -> float | None:
    """Give a new deployment the room its capped machine has left, when it asks for no share.

    For copies with whole accelerators and no ``gpu_memory_utilization`` the
    compiler uses ``DEFAULT_GPU_MEMORY_UTILIZATION``, which takes more than the
    cap on the server's own host (``faden tune`` keeps 0.70 there by default).
    Such a deployment gets the lower of that default and what the machine's cap
    leaves after the other models there, shared among its copies and rounded
    down to whole percent. The value is written into ``engine.config`` of
    *spec*, so the saved deployment shows what it runs with.

    A copy of one accelerator also asks Ray for that share of it
    (``resources.replica.gpus``), as a copy the operator sized to a share
    does. Ray holds for each copy what it asks for: a whole accelerator never
    fits where other models hold a share of it, and the copy would wait to
    start for good. Copies of several accelerators keep asking for whole ones.

    Left alone: an explicit value, copies that share an accelerator (they carry
    their share), copies Ray places among several machines, a machine without a
    cap, and a machine with less than ``MIN_DEFAULT_SHARE`` left, where
    ``check`` refuses with its sentence.

    Returns the share written, or None.
    """
    copies = copy_count(spec, DeploymentDesiredState.ACTIVE.value)
    if copies <= 0 or not _asks_for_no_share(spec):
        return None
    machines = await EnvironmentNodeDAO(session).machines(environment.id)
    config = with_server_machine(RayEnvironmentConfig.model_validate(environment.config_json or {}), machines)
    if not config.server_host_machine:
        return None
    node = landing_machine(spec, machines, config, environment.head_node_id) if machines else None
    capped = cap_of(node, config) if node is not None else None
    if node is None or capped is None:
        return None
    room = await _room_left(session, environment, node, capped[0], machines=machines, config=config)
    per_copy = _accelerators_per_copy(spec)
    room_per_copy = room / (copies * per_copy)
    share = min(DEFAULT_GPU_MEMORY_UTILIZATION, int(room_per_copy * 100 + _EPSILON) / 100)
    if share < MIN_DEFAULT_SHARE:
        return None
    _write_share(spec, share)
    if per_copy == 1:
        _write_gpus(spec, share)
    return share


async def room_beside_server(session: AsyncSession, environment: InferenceEnvironment) -> dict[str, Any] | None:
    """The room the server's machine has left, for the console's form, or None.

    Set only where a new deployment's copies land on that machine without a
    pin (``landing_machine``) and it has a cap: there ``fill_default_share``
    gives a copy that asks for no share the room left, shared among its
    copies, at most ``DEFAULT_GPU_MEMORY_UTILIZATION`` and at least
    ``MIN_DEFAULT_SHARE``. ``room`` is in accelerators' worth of memory, as
    ``fill_default_share`` counts it, never below 0, and not rounded: the
    form rounds it down to whole percent with the same slack.
    """
    machines = await EnvironmentNodeDAO(session).machines(environment.id)
    if not machines:
        return None
    config = with_server_machine(RayEnvironmentConfig.model_validate(environment.config_json or {}), machines)
    if not config.server_host_machine:
        return None
    node = landing_machine({}, machines, config, environment.head_node_id)
    capped = cap_of(node, config) if node is not None else None
    if node is None or capped is None:
        return None
    room = await _room_left(session, environment, node, capped[0], machines=machines, config=config)
    return {
        "machine": str(node.id),
        "room": max(0.0, room),
        "default_share": DEFAULT_GPU_MEMORY_UTILIZATION,
        "min_share": MIN_DEFAULT_SHARE,
    }


async def check(
    session: AsyncSession,
    environment: InferenceEnvironment,
    spec: dict[str, Any],
    *,
    desired_state: str | None = None,
    previous: dict[str, Any] | None = None,
    previous_state: str | None = None,
    deployment_id: uuid.UUID | None = None,
) -> None:
    """Refuse *spec* when it adds load to a machine past its cap.

    *previous* and *previous_state* are what the deployment had before this
    change (None for a new one); *deployment_id* leaves its own stored load out
    of what the machine already carries.

    Raises:
        AdmissionRefused: naming the machine, its cap, what the other models
            already take and what this deployment would take.
    """
    machines = await EnvironmentNodeDAO(session).machines(environment.id)
    config = with_server_machine(RayEnvironmentConfig.model_validate(environment.config_json or {}), machines)
    if not machines or not config.server_host_machine:
        return
    head_id = environment.head_node_id

    def load_of(this: dict[str, Any], state: str | None) -> _Load | None:
        return _load_of(this, state, machines=machines, config=config, head_id=head_id)

    wanted = load_of(spec, desired_state)
    if wanted is None or wanted.load <= 0:
        return
    capped = cap_of(wanted.machine, config)
    if capped is None:
        return
    before = load_of(previous, previous_state) if previous is not None else None
    if before is not None and str(before.machine.id) == str(wanted.machine.id) and wanted.load <= before.load + _EPSILON:
        return  # no more than it had there: never refuse a step down

    used = await _used_by_others(
        session, environment, wanted.machine, machines=machines, config=config, deployment_id=deployment_id,
    )

    cap, source = capped
    accelerators = max(1, int((wanted.machine.capabilities_json or {}).get("gpu_count") or 0))
    limit = cap * accelerators
    if used + wanted.load <= limit + _EPSILON:
        return
    name = wanted.machine.agent_id or wanted.machine.host or str(wanted.machine.id)
    raise AdmissionRefused(
        f"{name} lets this cluster's models take {_pct(cap)} of its accelerator memory together ({source}). "
        f"The other models there already take {_pct(used / accelerators)}, and this deployment would take "
        f"{_pct(wanted.load / accelerators)}. Lower its share or copies, run it on another machine, or raise the cap."
    )


def _pct(share: float) -> str:
    """A share as people read it: 0.45 is '45 %'."""
    return f"{share * 100:.0f} %"
