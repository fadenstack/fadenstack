"""Machines joining and leaving a running cluster, and draining one (``services/inference/membership.py``).

Draining used to be a flag on the machine's row: nothing reached Ray, its
copies kept serving where they were, and the tooltip promised they would move.
Adding a machine to a running cluster wrote a row that a health check later
"rejoined" on the wrong address without the model's files; removing one
deleted the row and left the machine in Ray, serving.

The plan (:func:`plan_drain`) is a function of what the head reports; the
flows run against a stand-in for the agents' commands.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from faden_backend.db.dao.node_control_dao import NodeControlDAO
from faden_backend.db.models.inference import (
    DeploymentPhase,
    InferenceControlPlane,
    InferenceDeployment,
    InferenceEnvironment,
    InferenceEnvironmentNode,
)
from faden_backend.db.models.llm import LLMModel, ModelSource, ModelStatus
from faden_backend.db.models.node_control import InfraNode
from faden_backend.services.inference import membership
from faden_backend.services.inference.membership import MembershipError, copies_on, lower_first, plan_drain

HEAD, WORKER, THIRD = "h" * 56, "w" * 56, "t" * 56


def _node(node_id: str, gpu_free: float, *, status: str = "RUNNING", ip: str = "") -> dict[str, Any]:
    return {"node_id": node_id, "ip": ip, "status": status, "available": {"GPU": gpu_free, "CPU": 10.0},
            "total": {"GPU": 1.0, "CPU": 20.0}}


def _copy(app: str, bundles: list[tuple[str, float]], *, strategy: str = "PACK", name: str | None = None) -> dict[str, Any]:
    return {
        "app": app, "deployment": "LLMServer:m", "replica_id": name or app, "actor_name": name or f"SERVE_REPLICA::{app}",
        "state": "RUNNING", "node_id": bundles[0][0], "strategy": strategy,
        "bundles": [{"node_id": node, "resources": {"GPU": gpu, "CPU": 1.0} if gpu else {"CPU": 1.0}}
                    for node, gpu in bundles],
    }


# --------------------------------------------------------------------------
# Which copies can move
# --------------------------------------------------------------------------


def test_a_copy_moves_where_there_is_room_and_says_where() -> None:
    plan = plan_drain(
        {"nodes": [_node(HEAD, 0.6), _node(WORKER, 0.5)], "replicas": [_copy("faden-a", [(WORKER, 0.5)])]},
        WORKER, names={HEAD: "gpu-01", WORKER: "gpu-02"},
        deployments={"faden-a": {"deployment_id": "a", "name": "qwen-chat"}},
    )
    assert plan["moving"] == 1 and plan["stopping"] == 0
    (copy,) = plan["copies"]
    assert copy["name"] == "qwen-chat" and copy["moves"] is True and copy["to"] == ["gpu-01"]
    assert copy["spans"] == ["gpu-02"] and copy["gpus"] == 0.5


def test_a_copy_with_no_room_would_stop_and_the_plan_says_why() -> None:
    plan = plan_drain({"nodes": [_node(HEAD, 0.2), _node(WORKER, 0.5)],
                       "replicas": [_copy("faden-a", [(WORKER, 0.5)])]}, WORKER)
    (copy,) = plan["copies"]
    assert copy["moves"] is False and plan["stopping"] == 1
    assert copy["reason"] == "It needs 0.5 GPU; the most another machine has free is 0.2 GPU."


def test_copies_compete_for_the_same_room() -> None:
    plan = plan_drain({"nodes": [_node(HEAD, 0.6), _node(WORKER, 0.0)], "replicas": [
        _copy("faden-a", [(WORKER, 0.5)], name="a1"), _copy("faden-b", [(WORKER, 0.4)], name="b1")]}, WORKER)
    assert [(c["replica_id"], c["moves"]) for c in plan["copies"]] == [("a1", True), ("b1", False)]


def test_a_copy_spread_over_two_machines_needs_room_for_both_halves() -> None:
    # TP=2 over the DGX pair: one GPU on each machine. Draining one of them
    # needs two whole GPUs elsewhere -- the half on the other machine is
    # still held while the replacement starts.
    spread = _copy("faden-27b", [(HEAD, 1.0), (WORKER, 1.0)])
    plan = plan_drain({"nodes": [_node(HEAD, 0.0), _node(WORKER, 0.0)], "replicas": [spread]}, WORKER,
                      names={HEAD: "gpu-01", WORKER: "gpu-02"})
    (copy,) = plan["copies"]
    assert copy["moves"] is False and copy["spans"] == ["gpu-01", "gpu-02"]
    assert copy["reason"] == "It needs 2 GPU; the most another machine has free is 0 GPU."


def test_pack_spills_over_and_strict_pack_does_not() -> None:
    nodes = [_node(HEAD, 1.0), _node(THIRD, 1.0), _node(WORKER, 0.0)]
    two_gpus = [(WORKER, 1.0), (WORKER, 1.0)]
    assert plan_drain({"nodes": nodes, "replicas": [_copy("faden-a", two_gpus)]}, WORKER)["moving"] == 1
    strict = plan_drain({"nodes": nodes, "replicas": [_copy("faden-a", two_gpus, strategy="STRICT_PACK")]}, WORKER)
    assert strict["stopping"] == 1


def test_a_machine_without_the_models_files_is_no_destination() -> None:
    plan = plan_drain(
        {"nodes": [_node(HEAD, 1.0), _node(WORKER, 0.0)], "replicas": [_copy("faden-a", [(WORKER, 0.5)])]},
        WORKER, deployments={"faden-a": {"ready_nodes": {WORKER}}},
    )
    assert plan["copies"][0]["reason"] == "No other machine holds this model's files yet."


def test_draining_and_dead_machines_take_nothing_and_small_parts_are_only_counted() -> None:
    plan = plan_drain({"nodes": [_node(HEAD, 1.0, status="DRAINING"), _node(THIRD, 1.0, status="DEAD"),
                                 _node(WORKER, 0.0)],
                       "replicas": [_copy("faden-a", [(WORKER, 0.5)]), _copy("faden-a", [(WORKER, 0.0)], name="router")]},
                      WORKER)
    assert plan["copies"][0]["reason"] == "The cluster has no other machine that can take it."
    assert plan["other_parts"] == 1 and len(plan["copies"]) == 1


def test_a_copy_needs_the_memory_its_engine_asks_for_not_only_the_gpu_share() -> None:
    # The DGX pair, 5 October: the 27B's copy (0.7 GPU, 70 % of the GB10's
    # memory) fitted the share left on the head (0.8 GPU) but vLLM refused to
    # start it there: 69 of the 85 GiB it asks for were free.
    total = 130_663_055_360.0
    placement = {"nodes": [_node(HEAD, 0.8), _node(WORKER, 0.3)], "replicas": [_copy("faden-27b", [(WORKER, 0.7)])]}
    deployments = {"faden-27b": {"name": "qwen3-8-27b-fp8", "memory_fraction": 0.7}}
    short = plan_drain(placement, WORKER, deployments=deployments,
                       memory={HEAD: {"free": 74_380_000_000.0, "total": total}})
    (copy,) = short["copies"]
    assert copy["moves"] is False
    assert copy["reason"] == "It needs about 91 GB of GPU memory; the most another machine has free is 74 GB."
    room = plan_drain(placement, WORKER, deployments=deployments,
                      memory={HEAD: {"free": 100_000_000_000.0, "total": total}})
    assert room["copies"][0]["moves"] is True


def test_the_memory_share_follows_the_compiler() -> None:
    from faden_backend.services.inference.membership import memory_fraction

    assert memory_fraction({"resources": {"replica": {"gpus": 0.7}}, "engine": {"config": {"gpu_memory_utilization": 0.7}}}) == 0.7
    assert memory_fraction({"resources": {"replica": {"gpus": 0.2}}}) == 0.2, "a shared GPU: its share"
    assert memory_fraction({"resources": {"replica": {"gpus": 0.5}}, "engine": {"config": {"gpu_memory_utilization": 0.9}}}) == 0.5
    assert memory_fraction({"resources": {"replica": {"gpus": 1}}}) == 0.8, "a whole GPU: the compiler's default"
    assert memory_fraction({"resources": {"replica": {"gpus": 1}}, "engine": {"config": {"gpu_memory_utilization": 0.6}}}) == 0.6


def test_copies_on_lists_the_gpu_copies_still_holding_the_machine() -> None:
    placement = {"replicas": [_copy("faden-a", [(HEAD, 0.5)]), _copy("faden-b", [(HEAD, 1.0), (WORKER, 1.0)]),
                              _copy("faden-c", [(WORKER, 0.0)])]}
    assert [r["app"] for r in copies_on(placement, WORKER)] == ["faden-b"]


def _stuck(*names_by_app: tuple[str, str]) -> list[dict[str, Any]]:
    return [{"app": app, "actor_name": name, "moves": False} for app, name in names_by_app]


def test_a_model_whose_other_copies_run_on_the_head_is_lowered_before_the_drain() -> None:
    # Serve 2.58 stops copies off the head first: with the head and the
    # draining machine only, the copy it stops is the one here.
    placement = {"replicas": [_copy("faden-a", [(WORKER, 0.5)], name="a-w"), _copy("faden-a", [(HEAD, 0.5)], name="a-h"),
                              _copy("faden-b", [(WORKER, 1.0)], name="b-w")]}
    stuck = _stuck(("faden-a", "a-w"), ("faden-b", "b-w"))
    assert lower_first(placement, WORKER, HEAD, stuck) == stuck


@pytest.mark.parametrize(
    ("why", "replicas", "stuck"),
    [
        ("a copy on a third machine Serve could stop instead",
         [_copy("faden-a", [(WORKER, 0.5)], name="a-w"), _copy("faden-a", [(THIRD, 0.5)], name="a-t")],
         [("faden-a", "a-w")]),
        ("a copy here that moves, which Serve could stop instead",
         [_copy("faden-a", [(WORKER, 0.3)], name="a-1"), _copy("faden-a", [(WORKER, 0.3)], name="a-2")],
         [("faden-a", "a-2")]),
        ("a copy that does not run yet, which Serve stops first",
         [_copy("faden-a", [(WORKER, 0.5)], name="a-w"), {**_copy("faden-a", [(HEAD, 0.5)], name="a-h"), "state": "STARTING"}],
         [("faden-a", "a-w")]),
        ("a copy restarted since the plan",
         [_copy("faden-a", [(WORKER, 0.5)], name="a-new")],
         [("faden-a", "a-w")]),
        ("a copy Serve reports on no machine",
         [{**_copy("faden-a", [(WORKER, 0.5)], name="a-w"), "node_id": None}],
         [("faden-a", "a-w")]),
    ],
)
def test_a_model_serve_could_stop_the_wrong_copy_of_is_lowered_after_the_drain(
    why: str, replicas: list[dict[str, Any]], stuck: list[tuple[str, str]],
) -> None:
    assert lower_first({"replicas": replicas}, WORKER, HEAD, _stuck(*stuck)) == [], why


def test_nothing_is_lowered_first_without_the_head_in_ray() -> None:
    placement = {"replicas": [_copy("faden-a", [(WORKER, 0.5)], name="a-w")]}
    assert lower_first(placement, WORKER, None, _stuck(("faden-a", "a-w"))) == []


# --------------------------------------------------------------------------
# The flows
# --------------------------------------------------------------------------


async def _machine(session: AsyncSession, host: str, *, caps: dict[str, Any] | None = None, status: str = "healthy") -> InfraNode:
    node = InfraNode(agent_id=f"spark-{uuid.uuid4().hex[:6]}", host=host, status=status,
                     capabilities_json={"ray_drain": 1, **(caps or {})})
    session.add(node)
    await session.flush()
    return node


async def _cluster(session: AsyncSession, *, status: str = "ready") -> tuple[InferenceEnvironment, InfraNode, InfraNode]:
    head = await _machine(session, "192.0.2.71")
    worker = await _machine(session, "192.0.2.49")
    plane = InferenceControlPlane(name=f"cp-{uuid.uuid4().hex[:6]}", driver="ray")
    session.add(plane)
    await session.flush()
    env = InferenceEnvironment(
        control_plane_id=plane.id, name=f"pair-{uuid.uuid4().hex[:6]}", desired_state="running",
        status=status, head_node_id=head.id, generation=3, observed_generation=3,
        observed_status_json={
            "converged_generation": 3,
            "resolved_fabric": {"cidr": "10.100.0.0/24", "fabric_type": "roce", "node_bindings": {
                str(head.id): {"node_id": str(head.id), "interface": "enp1", "ip": "10.100.0.2"},
                str(worker.id): {"node_id": str(worker.id), "interface": "enp1", "ip": "10.100.0.1"},
            }},
            "network": {"node_bindings": {str(head.id): {"ip": "10.100.0.2"}, str(worker.id): {"ip": "10.100.0.1"}}},
        },
    )
    session.add(env)
    await session.flush()
    for node, role in ((head, "head"), (worker, "worker")):
        session.add(InferenceEnvironmentNode(environment_id=env.id, node_id=node.id, role=role, observed_json={}))
    await session.flush()
    return env, head, worker


async def _drain(session: AsyncSession, env: InferenceEnvironment, node: InfraNode) -> dict[str, Any] | None:
    """The drain recorded on *node*'s membership row in *env* (None when there is none, or no row)."""
    row = (await session.execute(select(InferenceEnvironmentNode).where(
        InferenceEnvironmentNode.environment_id == env.id, InferenceEnvironmentNode.node_id == node.id))).scalar_one_or_none()
    return (row.observed_json or {}).get("drain") if row is not None else None


def _placement(*replicas: dict[str, Any], head_free: float = 0.6) -> dict[str, Any]:
    return {"nodes": [_node(HEAD, head_free, ip="10.100.0.2"), _node(WORKER, 0.0, ip="10.100.0.1")],
            "replicas": list(replicas), "serve_running": True, "drain_patch_active": True}


def _three(*replicas: dict[str, Any]) -> dict[str, Any]:
    """A head, the machine to drain and a third machine, none with room."""
    return {"nodes": [_node(HEAD, 0.0, ip="10.100.0.2"), _node(WORKER, 0.0, ip="10.100.0.1"),
                      _node(THIRD, 0.0, ip="10.100.0.3")],
            "replicas": list(replicas), "serve_running": True, "drain_patch_active": True}


class _Client:
    """The agents' answers: where the copies run, and what was asked."""

    def __init__(self, *placements: dict[str, Any]) -> None:
        self.placements = list(placements)
        self.calls: list[tuple[str, Any]] = []
        self.bundles: list[Any] = []

    async def describe_placement(self, *, head_node_id: Any, budget_sec: float | None = None) -> dict[str, Any]:
        self.calls.append(("placement", head_node_id))
        return self.placements[0] if len(self.placements) == 1 else self.placements.pop(0)

    async def enable_serve_drain(self, *, head_node_id: Any, key: str) -> dict[str, Any]:
        self.calls.append(("enable", head_node_id))
        return {"active": True}

    async def drain_node(self, *, node_id: Any, key: str) -> dict[str, Any]:
        self.calls.append(("drain", node_id))
        return {"accepted": True}

    async def stop_replicas(self, *, head_node_id: Any, actor_names: list[str], key: str) -> dict[str, Any]:
        self.calls.append(("stop", tuple(actor_names)))
        return {"stopped": actor_names}

    async def scale_serve_app(
        self, *, head_node_id: Any, app_name: str, replicas: int, idem_prefix: str, runtime_bundle: Any = None,
    ) -> dict[str, Any]:
        self.calls.append(("scale", (app_name, replicas)))
        self.bundles.append(runtime_bundle)
        return {"scaled": True}


class _Manager:
    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []

    async def leave_member(self, session: Any, environment: Any, node_id: Any, *, gateway: Any, tag: str) -> None:
        self.calls.append(("leave", node_id))

    async def rejoin_member(self, session: Any, environment: Any, member: Any, *, gateway: Any, tag: str, **_: Any) -> None:
        self.calls.append(("rejoin", member.node_id))


@pytest.fixture()
def client(monkeypatch: pytest.MonkeyPatch) -> _Client:
    fake = _Client(_placement(_copy("faden-a", [(WORKER, 0.5)], name="a1")))
    monkeypatch.setattr(membership, "_client", lambda gateway: fake)
    return fake


@pytest.mark.anyio()
async def test_the_head_cannot_be_drained(dbsession: AsyncSession, client: _Client) -> None:
    env, head, _worker = await _cluster(dbsession)
    plan = await membership.drain_plan(dbsession, None, head.id)
    assert plan["can_drain"] is False and "head" in plan["reason"]
    assert client.calls == [], "nothing is asked of the cluster for a drain that cannot happen"


@pytest.mark.anyio()
async def test_an_old_agent_cannot_drain(dbsession: AsyncSession, client: _Client) -> None:
    _env, _head, worker = await _cluster(dbsession)
    worker.capabilities_json = {}
    plan = await membership.drain_plan(dbsession, None, worker.id)
    assert plan["can_drain"] is False and "0.2.6" in plan["reason"]


@pytest.mark.anyio()
async def test_the_plan_finds_the_machine_in_ray_by_its_network_address(dbsession: AsyncSession, client: _Client) -> None:
    env, head, worker = await _cluster(dbsession)
    plan = await membership.drain_plan(dbsession, None, worker.id)
    assert plan["can_drain"] is True and plan["ray_node_id"] == WORKER
    assert plan["environment_id"] == str(env.id)
    (copy,) = plan["copies"]
    assert copy["moves"] is True and copy["to"] == [head.agent_id]


@pytest.mark.anyio()
async def test_a_drain_that_would_stop_copies_waits_for_the_operator(dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    env, _head, worker = await _cluster(dbsession)
    fake = _Client(_placement(_copy("faden-a", [(WORKER, 0.5)], name="a1"), head_free=0.1))
    monkeypatch.setattr(membership, "_client", lambda gateway: fake)
    with pytest.raises(MembershipError, match="cannot move and would stop") as refused:
        await membership.start_drain(dbsession, None, worker.id)
    assert refused.value.plan["stopping"] == 1
    assert worker.draining is False, "nothing changed"

    await membership.start_drain(dbsession, None, worker.id, stop_unmovable=True)
    entry = await _drain(dbsession, env, worker)
    assert entry["state"] == "starting" and entry["stop_unmovable"] is True and entry["ray_node_id"] == WORKER
    assert worker.draining is True and worker.status == "draining"
    assert env.observed_generation < env.generation, "queued for the reconciler"


@pytest.mark.anyio()
async def test_a_drain_moves_the_copies_then_the_machine_leaves(dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    env, head, worker = await _cluster(dbsession)
    on_worker = _copy("faden-a", [(WORKER, 0.5)], name="a1")
    fake = _Client(_placement(on_worker), _placement(on_worker), _placement(on_worker), _placement())
    monkeypatch.setattr(membership, "_client", lambda gateway: fake)
    await membership.remove_member(dbsession, None, env.id, worker.id)
    manager = _Manager()

    # Pass 1: Ray drains the machine, Serve's controller left alone; one copy is still there.
    await membership.advance(dbsession, None, env, manager=manager, ctx={})
    assert ("drain", worker.id) in fake.calls and ("enable", head.id) not in fake.calls
    entry = await _drain(dbsession, env, worker)
    assert entry["state"] == "moving" and entry["left"] == 1 and entry["message"] == "Still moving 1 copy."

    # Pass 2: Serve has moved it; the machine leaves Ray and the cluster.
    await membership.advance(dbsession, None, env, manager=manager, ctx={})
    assert manager.calls == [("leave", worker.id)]
    assert await _drain(dbsession, env, worker) is None
    assert str(worker.id) not in env.observed_status_json["resolved_fabric"]["node_bindings"]
    rows = (await dbsession.execute(select(InferenceEnvironmentNode).where(
        InferenceEnvironmentNode.environment_id == env.id))).scalars().all()
    assert [r.node_id for r in rows] == [head.id]
    assert worker.draining is False


@pytest.mark.anyio()
async def test_copies_that_cannot_move_are_stopped_once_agreed(dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    env, _head, worker = await _cluster(dbsession)
    stuck = _copy("faden-27b", [(WORKER, 1.0)], name="big")
    fake = _Client(_placement(stuck, head_free=0.0))
    monkeypatch.setattr(membership, "_client", lambda gateway: fake)
    await membership.start_drain(dbsession, None, worker.id, stop_unmovable=True)
    await membership.advance(dbsession, None, env, manager=_Manager(), ctx={})
    assert ("stop", ("big",)) in fake.calls
    assert (await _drain(dbsession, env, worker))["state"] == "drained"


async def _deployment(
    session: AsyncSession, env: InferenceEnvironment, *, replicas: int, scaler: bool = True, shape: str = "s1",
) -> InferenceDeployment:
    model = LLMModel(display_name="27b", source=ModelSource.HUGGINGFACE, status=ModelStatus.AVAILABLE,
                     hf_repo_id=f"org/{uuid.uuid4().hex[:8]}", hf_revision="main")
    session.add(model)
    await session.flush()
    deployment = InferenceDeployment(
        environment_id=env.id, model_id=model.id, name=f"dep-{uuid.uuid4().hex[:8]}",
        spec_json={"scale": {"replicas": replicas}}, phase=DeploymentPhase.RUNNING.value, desired_state="active",
        generation=4, observed_generation=4,
        observed_status_json={"last_run": {"external_scaler": scaler}, "applied_shape_hash": shape},
    )
    session.add(deployment)
    await session.flush()
    return deployment


@pytest.mark.anyio()
async def test_a_model_with_a_copy_that_cannot_move_runs_one_copy_fewer(
    dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A lab cluster, 23 Dec 2026: Serve starts a replacement for every copy on a
    # draining machine, placed by GPU share alone, also for the 27B copy the
    # plan said stops (it needed 46 GB; the head had 30 GB free).
    env, _head, worker = await _cluster(dbsession)
    big = await _deployment(dbsession, env, replicas=2)
    app = f"faden-{big.id}"
    here = _copy(app, [(WORKER, 0.35)], name="big-w")
    fake = _Client(_placement(here, _copy(app, [(HEAD, 0.35)], name="big-h"), head_free=0.0))
    monkeypatch.setattr(membership, "_client", lambda gateway: fake)
    await membership.start_drain(dbsession, None, worker.id, stop_unmovable=True)
    manager = _Manager()

    start = len(fake.calls)
    await membership.advance(dbsession, None, env, manager=manager, ctx={})
    # Lowered before Ray drains the machine: Serve never sees a drain with the
    # higher count, so it starts no replacement.
    assert fake.calls[start:] == [("placement", env.head_node_id), ("scale", (app, 1)), ("drain", worker.id),
                                  ("placement", env.head_node_id), ("stop", ("big-w",))]
    assert big.spec_json["scale"]["replicas"] == 1 and big.generation == 5
    entry = await _drain(dbsession, env, worker)
    assert entry["state"] == "drained"
    assert entry["lowered"] == {app: {"deployment_id": str(big.id), "replicas": 2, "to": 1}}

    # Stopping the drain gives the model its copies back once the machine is in again.
    await membership.stop_drain(dbsession, worker.id)
    await membership.advance(dbsession, None, env, manager=manager, ctx={})
    assert manager.calls == [("rejoin", worker.id)]
    assert big.spec_json["scale"]["replicas"] == 2 and big.generation == 6
    assert [c for c in fake.calls if c[0] == "scale"] == [("scale", (app, 1))], "lowered once"


@pytest.mark.anyio()
async def test_a_model_with_a_copy_on_a_third_machine_is_lowered_at_once_after_the_drain(
    dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Lowered first, Serve could stop the copy on the third machine instead of
    # the one here. So right after the drain, before the placement read.
    env, _head, worker = await _cluster(dbsession)
    big = await _deployment(dbsession, env, replicas=2)
    app = f"faden-{big.id}"
    fake = _Client(_three(_copy(app, [(WORKER, 0.35)], name="b-w"), _copy(app, [(THIRD, 0.35)], name="b-t")))
    monkeypatch.setattr(membership, "_client", lambda gateway: fake)
    await membership.start_drain(dbsession, None, worker.id, stop_unmovable=True)
    start = len(fake.calls)
    await membership.advance(dbsession, None, env, manager=_Manager(), ctx={})
    assert fake.calls[start:] == [("placement", env.head_node_id), ("drain", worker.id), ("scale", (app, 1)),
                                  ("placement", env.head_node_id), ("stop", ("b-w",))]
    assert big.spec_json["scale"]["replicas"] == 1
    assert (await _drain(dbsession, env, worker))["lowered"][app]["to"] == 1
    # The reconciler applies this generation without asking Serve for 1 copy again.
    assert big.observed_status_json["last_scale"]["replicas"] == 1
    assert big.observed_status_json["last_scale"]["generation"] == big.generation


@pytest.mark.anyio()
async def test_a_drain_ray_refuses_gives_back_the_count_lowered_before_it(
    dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from faden_backend.services.inference.drivers.ray.client import RayCommandError

    env, _head, worker = await _cluster(dbsession)
    big = await _deployment(dbsession, env, replicas=2)
    app = f"faden-{big.id}"
    fake = _Client(_placement(_copy(app, [(WORKER, 0.35)], name="b-w"), _copy(app, [(HEAD, 0.35)], name="b-h"),
                              head_free=0.0))

    async def refuse(**_: Any) -> dict[str, Any]:
        raise RayCommandError(command_type="drain_ray_node", node_id=None, error_code="runtime_error",
                              error_message="Ray refused the drain")

    fake.drain_node = refuse  # type: ignore[method-assign]
    monkeypatch.setattr(membership, "_client", lambda gateway: fake)
    await membership.start_drain(dbsession, None, worker.id, stop_unmovable=True)
    await membership.advance(dbsession, None, env, manager=_Manager(), ctx={})
    entry = await _drain(dbsession, env, worker)
    assert entry["state"] == "failed" and "lowered" not in entry
    assert [c for c in fake.calls if c[0] == "scale"] == [("scale", (app, 1))]
    assert big.spec_json["scale"]["replicas"] == 2 and big.generation == 6, "lowered, then given back"


@pytest.mark.anyio()
async def test_stopping_a_drain_before_ray_drained_gives_back_a_count_lowered_first(
    dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    env, _head, worker = await _cluster(dbsession)
    big = await _deployment(dbsession, env, replicas=2)
    app = f"faden-{big.id}"
    fake = _Client(_placement(_copy(app, [(WORKER, 0.35)], name="b-w"), _copy(app, [(HEAD, 0.35)], name="b-h"),
                              head_free=0.0))

    async def gone(**_: Any) -> dict[str, Any]:
        raise RuntimeError("the machine did not answer")

    fake.drain_node = gone  # type: ignore[method-assign]
    monkeypatch.setattr(membership, "_client", lambda gateway: fake)
    await membership.start_drain(dbsession, None, worker.id, stop_unmovable=True)
    await membership.advance(dbsession, None, env, manager=_Manager(), ctx={})
    entry = await _drain(dbsession, env, worker)
    assert entry["state"] == "starting" and entry["lowered"][app]["to"] == 1 and not entry.get("ray_drained")
    assert big.spec_json["scale"]["replicas"] == 1

    manager = _Manager()
    result = await membership.stop_drain(dbsession, worker.id)
    assert result["resuming"] is False and await _drain(dbsession, env, worker) is None
    assert big.spec_json["scale"]["replicas"] == 2
    await membership.advance(dbsession, None, env, manager=manager, ctx={})
    assert manager.calls == [], "never drained in Ray: no rejoin"


@pytest.mark.anyio()
async def test_a_model_with_every_copy_on_the_machine_stops_and_starts_again(
    dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    env, _head, worker = await _cluster(dbsession)
    small = await _deployment(dbsession, env, replicas=1)
    app = f"faden-{small.id}"
    fake = _Client(_placement(_copy(app, [(WORKER, 1.0)], name="s1"), head_free=0.0))
    monkeypatch.setattr(membership, "_client", lambda gateway: fake)
    await membership.start_drain(dbsession, None, worker.id, stop_unmovable=True)
    await membership.advance(dbsession, None, env, manager=_Manager(), ctx={})
    assert ("scale", (app, 0)) in fake.calls
    assert small.desired_state == "stopped" and small.phase == "stopping"
    assert small.spec_json["scale"]["replicas"] == 1, "its count is kept for when it starts again"

    await membership.stop_drain(dbsession, worker.id)
    await membership.advance(dbsession, None, env, manager=_Manager(), ctx={})
    assert small.desired_state == "active"


@pytest.mark.anyio()
async def test_a_model_the_drain_stopped_and_the_operator_changed_since_stays_stopped(
    dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    env, _head, worker = await _cluster(dbsession)
    small = await _deployment(dbsession, env, replicas=1)
    app = f"faden-{small.id}"
    fake = _Client(_placement(_copy(app, [(WORKER, 1.0)], name="s1"), head_free=0.0))
    monkeypatch.setattr(membership, "_client", lambda gateway: fake)
    await membership.start_drain(dbsession, None, worker.id, stop_unmovable=True)
    await membership.advance(dbsession, None, env, manager=_Manager(), ctx={})
    assert small.desired_state == "stopped" and small.generation == 5

    # The operator saved it while stopped (or stopped it again): their state stays.
    small.generation += 1
    await membership.stop_drain(dbsession, worker.id)
    await membership.advance(dbsession, None, env, manager=_Manager(), ctx={})
    assert small.desired_state == "stopped" and small.generation == 6


@pytest.mark.anyio()
@pytest.mark.parametrize("first", ["x", "y"])
async def test_a_model_one_drain_lowered_and_another_stopped_comes_back_whole(
    first: str, dbsession: AsyncSession,
) -> None:
    # X took one copy off a model of two; Y then held its last copy and
    # stopped it. Stopping both drains, in either order, runs it with two.
    env, head, worker = await _cluster(dbsession)
    big = await _deployment(dbsession, env, replicas=2)
    app = f"faden-{big.id}"
    fake = _Client(_placement())
    machines = {"x": worker, "y": head}
    for name, node in machines.items():
        entry: dict[str, Any] = {"state": "moving", "ray_drained": True}
        await membership._lower_counts(  # noqa: SLF001
            dbsession, fake, env, entry, [{"app": app, "actor_name": f"{name}1"}], key=name, node_id=node.id,
        )
        membership._set_drain(await _member(dbsession, env, node), entry)  # noqa: SLF001
        await dbsession.flush()
    assert big.spec_json["scale"]["replicas"] == 1 and big.desired_state == "stopped"

    for name in [first, "y" if first == "x" else "x"]:
        member = await _member(dbsession, env, machines[name])
        await membership._restore_counts(dbsession, env.id, machines[name].id, membership._drain_of(member))  # noqa: SLF001
        membership._set_drain(member, None)  # noqa: SLF001
        await dbsession.flush()
    assert big.spec_json["scale"]["replicas"] == 2 and big.desired_state == "active"


@pytest.mark.anyio()
async def test_a_count_changed_meanwhile_is_not_put_back(dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    env, _head, worker = await _cluster(dbsession)
    big = await _deployment(dbsession, env, replicas=3)
    app = f"faden-{big.id}"
    fake = _Client(_placement(_copy(app, [(WORKER, 0.35)], name="b1"), head_free=0.0))
    monkeypatch.setattr(membership, "_client", lambda gateway: fake)
    await membership.start_drain(dbsession, None, worker.id, stop_unmovable=True)
    await membership.advance(dbsession, None, env, manager=_Manager(), ctx={})
    assert big.spec_json["scale"]["replicas"] == 2
    big.spec_json = {"scale": {"replicas": 4}}
    await membership.stop_drain(dbsession, worker.id)
    await membership.advance(dbsession, None, env, manager=_Manager(), ctx={})
    assert big.spec_json["scale"]["replicas"] == 4


@pytest.mark.anyio()
@pytest.mark.parametrize("kind", ["no_scaler", "no_shape", "failed", "stopped"])
async def test_a_model_that_cannot_scale_in_place_keeps_its_count(
    kind: str, dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A failed deployment, or one without the shape of what was applied, the
    # deployment reconciler would deploy again: every copy restarted, also
    # those that stay.
    env, _head, worker = await _cluster(dbsession)
    old = await _deployment(
        dbsession, env, replicas=2, scaler=kind != "no_scaler", shape="s1" if kind != "no_shape" else "",
    )
    if kind == "failed":
        old.phase = DeploymentPhase.FAILED.value
    if kind == "stopped":
        old.desired_state = "stopped"  # its copies are going anyway; Stop drain must not start it
    await dbsession.flush()
    app = f"faden-{old.id}"
    fake = _Client(_placement(_copy(app, [(WORKER, 0.35)], name="o1"), head_free=0.0))
    monkeypatch.setattr(membership, "_client", lambda gateway: fake)
    await membership.start_drain(dbsession, None, worker.id, stop_unmovable=True)
    await membership.advance(dbsession, None, env, manager=_Manager(), ctx={})
    assert ("stop", ("o1",)) in fake.calls and not [c for c in fake.calls if c[0] == "scale"]
    assert old.spec_json["scale"]["replicas"] == 2 and old.generation == 4
    assert "lowered" not in (await _drain(dbsession, env, worker))


@pytest.mark.anyio()
async def test_the_scale_names_the_cluster_s_runtime_container(
    dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Without the bundle the agent answers "no_container" and nothing is lowered.
    env, _head, worker = await _cluster(dbsession)
    big = await _deployment(dbsession, env, replicas=2)
    app = f"faden-{big.id}"
    fake = _Client(_placement(_copy(app, [(WORKER, 0.35)], name="b1"), head_free=0.0))
    monkeypatch.setattr(membership, "_client", lambda gateway: fake)

    async def bundle(session: Any, environment: Any) -> dict[str, Any]:
        assert environment.id == env.id
        return {"name": "faden-ray-runtime"}

    monkeypatch.setattr(membership, "_runtime_bundle", bundle)
    await membership.start_drain(dbsession, None, worker.id, stop_unmovable=True)
    await membership.advance(dbsession, None, env, manager=_Manager(), ctx={})
    assert fake.bundles == [{"name": "faden-ray-runtime"}]


class _StoppedWhileScaling(_Client):
    """Stop drain from the console while Serve scales (a pass can take minutes)."""

    def __init__(self, session: AsyncSession, node_id: uuid.UUID, *placements: dict[str, Any]) -> None:
        super().__init__(*placements)
        self.session, self.node_id = session, node_id

    async def scale_serve_app(self, **kwargs: Any) -> dict[str, Any]:
        await membership.stop_drain(self.session, self.node_id)
        return await super().scale_serve_app(**kwargs)


@pytest.mark.anyio()
async def test_a_drain_stopped_while_it_lowers_a_count_still_gives_it_back(
    dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    env, _head, worker = await _cluster(dbsession)
    big = await _deployment(dbsession, env, replicas=2)
    app = f"faden-{big.id}"
    # A copy on a third machine: the count goes down right after the drain.
    fake = _StoppedWhileScaling(dbsession, worker.id, _three(_copy(app, [(WORKER, 0.35)], name="b1"),
                                                             _copy(app, [(THIRD, 0.35)], name="b2")))
    monkeypatch.setattr(membership, "_client", lambda gateway: fake)
    await membership.start_drain(dbsession, None, worker.id, stop_unmovable=True)
    manager = _Manager()

    # The stop saw a drain not yet in Ray and dropped it; the pass had drained
    # the machine in Ray and lowered the count: both are undone.
    await membership.advance(dbsession, None, env, manager=manager, ctx={})
    entry = await _drain(dbsession, env, worker)
    assert entry["state"] == "resuming" and entry["ray_drained"] is True
    assert entry["lowered"] == {app: {"deployment_id": str(big.id), "replicas": 2, "to": 1}}

    # Draining it again would replace the record that gives the count back.
    plan = await membership.drain_plan(dbsession, None, worker.id)
    assert plan["can_drain"] is False and "is still rejoining" in plan["reason"]
    with pytest.raises(membership.MembershipError):
        await membership.start_drain(dbsession, None, worker.id, stop_unmovable=True)

    await membership.advance(dbsession, None, env, manager=manager, ctx={})
    assert manager.calls == [("rejoin", worker.id)] and big.spec_json["scale"]["replicas"] == 2


@pytest.mark.anyio()
async def test_a_drain_stopped_while_a_count_goes_down_first_is_not_drained(
    dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Lowered before the drain, and stopped meanwhile: Ray never drains the
    # machine, so it needs no rejoin (that restarts its copies), and the
    # count comes back.
    env, _head, worker = await _cluster(dbsession)
    big = await _deployment(dbsession, env, replicas=2)
    app = f"faden-{big.id}"
    fake = _StoppedWhileScaling(dbsession, worker.id, _placement(
        _copy(app, [(WORKER, 0.35)], name="b-w"), _copy(app, [(HEAD, 0.35)], name="b-h"), head_free=0.0))
    monkeypatch.setattr(membership, "_client", lambda gateway: fake)
    await membership.start_drain(dbsession, None, worker.id, stop_unmovable=True)
    manager = _Manager()
    await membership.advance(dbsession, None, env, manager=manager, ctx={})
    assert ("drain", worker.id) not in fake.calls and ("scale", (app, 1)) in fake.calls
    assert await _drain(dbsession, env, worker) is None
    assert big.spec_json["scale"]["replicas"] == 2 and big.generation == 6
    await membership.advance(dbsession, None, env, manager=manager, ctx={})
    assert manager.calls == []


@pytest.mark.anyio()
async def test_a_drain_stopped_while_the_drain_call_fails_gives_back_the_count(
    dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    env, _head, worker = await _cluster(dbsession)
    big = await _deployment(dbsession, env, replicas=2)
    app = f"faden-{big.id}"
    fake = _Client(_placement(_copy(app, [(WORKER, 0.35)], name="b-w"), _copy(app, [(HEAD, 0.35)], name="b-h"),
                              head_free=0.0))

    async def stopped_then_gone(**_: Any) -> dict[str, Any]:
        await membership.stop_drain(dbsession, worker.id)
        raise RuntimeError("the machine did not answer")

    fake.drain_node = stopped_then_gone  # type: ignore[method-assign]
    monkeypatch.setattr(membership, "_client", lambda gateway: fake)
    await membership.start_drain(dbsession, None, worker.id, stop_unmovable=True)
    manager = _Manager()
    await membership.advance(dbsession, None, env, manager=manager, ctx={})
    assert await _drain(dbsession, env, worker) is None, "no rejoin queued: Ray never drained it"
    assert big.spec_json["scale"]["replicas"] == 2


class _ChangedWhileScaling(_Client):
    """A save from the console while Serve scales."""

    def __init__(self, session: AsyncSession, deployment: InferenceDeployment, *placements: dict[str, Any]) -> None:
        super().__init__(*placements)
        self.session, self.deployment = session, deployment

    async def scale_serve_app(self, **kwargs: Any) -> dict[str, Any]:
        self.deployment.spec_json = {"scale": {"replicas": 5}}
        self.deployment.generation += 1
        await self.session.flush()
        return await super().scale_serve_app(**kwargs)


@pytest.mark.anyio()
async def test_a_save_from_the_console_while_serve_scales_wins(
    dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    env, _head, worker = await _cluster(dbsession)
    big = await _deployment(dbsession, env, replicas=2)
    app = f"faden-{big.id}"
    fake = _ChangedWhileScaling(dbsession, big, _placement(_copy(app, [(WORKER, 0.35)], name="b1"), head_free=0.0))
    monkeypatch.setattr(membership, "_client", lambda gateway: fake)
    await membership.start_drain(dbsession, None, worker.id, stop_unmovable=True)
    await membership.advance(dbsession, None, env, manager=_Manager(), ctx={})
    assert big.spec_json["scale"]["replicas"] == 5 and big.generation == 5
    assert "lowered" not in (await _drain(dbsession, env, worker))


async def _member(session: AsyncSession, env: InferenceEnvironment, node: InfraNode) -> InferenceEnvironmentNode:
    return (await session.execute(select(InferenceEnvironmentNode).where(
        InferenceEnvironmentNode.environment_id == env.id, InferenceEnvironmentNode.node_id == node.id))).scalar_one()


@pytest.mark.anyio()
@pytest.mark.parametrize("first", ["x", "y"])
async def test_two_drains_that_lowered_one_model_each_give_back_their_own_copy(
    first: str, dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Machines X and Y each took one copy off a model of three: stopping
    # either drain gives back one copy, and both together three.
    env, head, worker = await _cluster(dbsession)
    big = await _deployment(dbsession, env, replicas=3)
    app = f"faden-{big.id}"
    fake = _Client(_placement())
    machines = {"x": worker, "y": head}
    for name, node in machines.items():
        entry: dict[str, Any] = {"state": "moving", "ray_drained": True}
        await membership._lower_counts(  # noqa: SLF001
            dbsession, fake, env, entry, [{"app": app, "actor_name": f"{name}1"}], key=name, node_id=node.id,
        )
        membership._set_drain(await _member(dbsession, env, node), entry)  # noqa: SLF001
        await dbsession.flush()
    assert big.spec_json["scale"]["replicas"] == 1

    order = [first, "y" if first == "x" else "x"]
    counts = []
    for name in order:
        node = machines[name]
        member = await _member(dbsession, env, node)
        await membership._restore_counts(dbsession, env.id, node.id, membership._drain_of(member))  # noqa: SLF001
        membership._set_drain(member, None)  # noqa: SLF001
        await dbsession.flush()
        counts.append(big.spec_json["scale"]["replicas"])
    assert counts == [2, 3]


@pytest.mark.anyio()
async def test_stopping_a_drain_rejoins_the_machine(dbsession: AsyncSession, client: _Client) -> None:
    env, _head, worker = await _cluster(dbsession)
    await membership.start_drain(dbsession, None, worker.id)
    await membership.advance(dbsession, None, env, manager=_Manager(), ctx={})
    assert (await _drain(dbsession, env, worker))["state"] == "moving"

    result = await membership.stop_drain(dbsession, worker.id)
    assert result["resuming"] is True and worker.draining is False
    manager = _Manager()
    await membership.advance(dbsession, None, env, manager=manager, ctx={})
    assert manager.calls == [("rejoin", worker.id)]
    assert await _drain(dbsession, env, worker) is None


@pytest.mark.anyio()
async def test_a_pass_never_overwrites_a_drain_changed_while_it_ran(dbsession: AsyncSession, client: _Client) -> None:
    env, _head, worker = await _cluster(dbsession)
    await membership.start_drain(dbsession, None, worker.id)
    row = (await dbsession.execute(select(InferenceEnvironmentNode).where(
        InferenceEnvironmentNode.node_id == worker.id))).scalar_one()
    membership._set_drain(row, {"state": "resuming", "ray_drained": True})  # the console's Stop drain, meanwhile
    await dbsession.flush()
    await membership._write_back(dbsession, row, "moving", {"state": "moving", "left": 0})
    assert (await _drain(dbsession, env, worker))["state"] == "resuming"


@pytest.mark.anyio()
async def test_stopping_a_drain_that_never_reached_ray_just_forgets_it(dbsession: AsyncSession, client: _Client) -> None:
    env, _head, worker = await _cluster(dbsession)
    await membership.start_drain(dbsession, None, worker.id)
    result = await membership.stop_drain(dbsession, worker.id)
    assert result["resuming"] is False and await _drain(dbsession, env, worker) is None


@pytest.mark.anyio()
async def test_a_drain_that_failed_before_ray_drained_is_forgotten_not_rejoined(
    dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Live on the DGX pair: the drain failed before Ray drained the machine.
    # Rejoining it would have restarted the only copy of the 27B, which was
    # running on it.
    from faden_backend.services.inference.drivers.ray.client import RayCommandError

    env, _head, worker = await _cluster(dbsession)
    fake = _Client(_placement(_copy("faden-a", [(WORKER, 0.5)], name="a1")))

    async def refuse(**_: Any) -> dict[str, Any]:
        raise RayCommandError(command_type="drain_ray_node", node_id=None, error_code="runtime_error",
                              error_message="No such file or directory")

    fake.drain_node = refuse  # type: ignore[method-assign]
    monkeypatch.setattr(membership, "_client", lambda gateway: fake)
    await membership.start_drain(dbsession, None, worker.id)
    await membership.advance(dbsession, None, env, manager=_Manager(), ctx={})
    entry = await _drain(dbsession, env, worker)
    assert entry["state"] == "failed" and "No such file" in entry["message"]

    result = await membership.stop_drain(dbsession, worker.id)
    assert result["resuming"] is False and await _drain(dbsession, env, worker) is None


@pytest.mark.anyio()
async def test_a_drain_never_restarts_serve_s_controller(dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    # A lab cluster, 23 Dec 2026: the drain restarted Serve's controller to load the
    # patch, and both copies of the 27B were gone before Ray drained the
    # machine; two new ones loaded on the head for minutes.
    env, head, worker = await _cluster(dbsession)
    unpatched = {**_placement(_copy("faden-a", [(WORKER, 0.5)], name="a1")), "drain_patch_active": False}
    fake = _Client(unpatched)
    monkeypatch.setattr(membership, "_client", lambda gateway: fake)

    plan = await membership.drain_plan(dbsession, None, worker.id)
    assert plan["can_drain"] is False and "started before it could follow drains" in plan["reason"]
    assert "Stop and start" in plan["reason"] and "note" not in plan
    with pytest.raises(membership.MembershipError):
        await membership.start_drain(dbsession, None, worker.id, stop_unmovable=True)
    assert worker.draining is False and await _drain(dbsession, env, worker) is None
    assert {c[0] for c in fake.calls} == {"placement"}, "nothing but a look at the cluster"

    # Nothing to move: the drain only keeps new work off the machine, and
    # still leaves the controller alone.
    fake.placements = [{**_placement(), "drain_patch_active": False}]
    plan = await membership.drain_plan(dbsession, None, worker.id)
    assert plan["can_drain"] is True and plan["copies"] == []
    await membership.start_drain(dbsession, None, worker.id)
    await membership.advance(dbsession, None, env, manager=_Manager(), ctx={})
    assert ("drain", worker.id) in fake.calls and ("enable", head.id) not in fake.calls
    assert (await _drain(dbsession, env, worker))["state"] == "drained"


@pytest.mark.anyio()
async def test_removing_a_machine_from_a_stopped_cluster_is_just_the_record(dbsession: AsyncSession, client: _Client) -> None:
    env, head, worker = await _cluster(dbsession, status="stopped")
    env.desired_state = "stopped"
    result = await membership.remove_member(dbsession, None, env.id, worker.id)
    assert result == {"removed": True, "pending": False}
    assert client.calls == []
    rows = (await dbsession.execute(select(InferenceEnvironmentNode.node_id).where(
        InferenceEnvironmentNode.environment_id == env.id))).scalars().all()
    assert rows == [head.id]


@pytest.mark.anyio()
async def test_a_plan_names_the_cluster_as_it_is(dbsession: AsyncSession, client: _Client) -> None:
    """A lab cluster, 23 Dec 2026: a cluster that was running and checking a machine read "<name> is stopped"."""
    env, _head, worker = await _cluster(dbsession)
    assert (await membership.drain_plan(dbsession, None, worker.id))["cluster_state"] == "running"
    env.status = "degraded"
    assert (await membership.drain_plan(dbsession, None, worker.id))["cluster_state"] == "running"
    env.status = "pending"
    assert (await membership.drain_plan(dbsession, None, worker.id))["cluster_state"] == "pending"
    env.desired_state, env.status = "stopped", "ready"
    assert (await membership.drain_plan(dbsession, None, worker.id))["cluster_state"] == "stopped"


@pytest.mark.parametrize(("status", "word"), [("failed", "failed"), ("preparing", "starting")])
@pytest.mark.anyio()
async def test_a_cluster_meant_to_run_that_is_not_ready_keeps_its_machines(
    dbsession: AsyncSession, client: _Client, status: str, word: str,
) -> None:
    """Taking the machine off the record alone would leave what Ray runs on it unseen."""
    env, head, worker = await _cluster(dbsession, status=status)
    plan = await membership.removal_plan(dbsession, None, env.id, worker.id)
    assert plan["can_drain"] is False and plan["cluster_state"] == status
    assert plan["reason"].startswith(f"{env.name} is {word} right now.")
    with pytest.raises(MembershipError, match="once the cluster is ready again"):
        await membership.remove_member(dbsession, None, env.id, worker.id)
    head_plan = await membership.removal_plan(dbsession, None, env.id, head.id)
    assert head_plan["can_drain"] is False, "nor its head"
    rows = (await dbsession.execute(select(InferenceEnvironmentNode.node_id).where(
        InferenceEnvironmentNode.environment_id == env.id))).scalars().all()
    assert sorted(map(str, rows)) == sorted([str(head.id), str(worker.id)])
    assert client.calls == []


@pytest.mark.anyio()
async def test_candidates_say_why_a_machine_cannot_join(dbsession: AsyncSession) -> None:
    env, _head, _worker = await _cluster(dbsession)
    fabric = {"network": {"fabrics": [{"cidr": "10.100.0.0/24", "ip": "10.100.0.3", "interface": "enp1", "is_up": True}]}}
    ready = await _machine(dbsession, "192.0.2.80", caps=fabric)
    no_link = await _machine(dbsession, "192.0.2.81")
    offline = await _machine(dbsession, "192.0.2.82", caps=fabric, status="offline")
    listed = {m["node_id"]: m for m in (await membership.candidates(dbsession, env.id))["machines"]}
    assert listed[str(ready.id)]["can_add"] is True
    assert listed[str(no_link.id)]["reasons"] == ["It has no address on the cluster's network (10.100.0.0/24)."]
    assert listed[str(offline.id)]["reasons"] == ["It is offline."]
    assert str(_head.id) not in listed, "members are not candidates"


@pytest.mark.anyio()
async def test_adding_a_machine_binds_it_checks_it_reaches_the_head_and_bumps_the_generation(
    dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from faden_backend.services.inference.planner import FabricValidation, MultiNodeFabricPlanner

    env, head, _worker = await _cluster(dbsession)
    fabric = {"network": {"fabrics": [{"cidr": "10.100.0.0/24", "ip": "10.100.0.3", "interface": "enp9",
                                       "is_up": True, "link_type": "roce", "speed_gbps": 200}]}}
    newcomer = await _machine(dbsession, "192.0.2.80", caps=fabric)
    probed: list[set[str]] = []
    reachable: list[bool | None] = [False, True]

    async def probe(self: Any, candidate: Any) -> FabricValidation:
        probed.append(set(candidate.node_bindings))
        return FabricValidation(performed=True, reachable=reachable.pop(0), detail="10.100.0.3 -> 10.100.0.2: refused")

    monkeypatch.setattr(MultiNodeFabricPlanner, "_probe_candidate", probe)
    with pytest.raises(MembershipError, match="could not reach the cluster's head"):
        await membership.add_members(dbsession, object(), env.id, [newcomer.id])
    assert str(newcomer.id) not in env.observed_status_json["resolved_fabric"]["node_bindings"]

    generation = env.generation
    await membership.add_members(dbsession, object(), env.id, [newcomer.id])
    assert probed[-1] == {str(head.id), str(newcomer.id)}, "the newcomer is checked against the head"
    binding = env.observed_status_json["resolved_fabric"]["node_bindings"][str(newcomer.id)]
    assert binding["ip"] == "10.100.0.3" and binding["interface"] == "enp9"
    assert env.generation == generation + 1
    roles = {r.node_id: r.role for r in (await dbsession.execute(select(InferenceEnvironmentNode).where(
        InferenceEnvironmentNode.environment_id == env.id))).scalars()}
    assert roles[newcomer.id] == "worker"


def test_a_binding_lost_to_a_stale_write_is_put_back_from_the_membership_row() -> None:
    from types import SimpleNamespace

    from faden_backend.services.inference.drivers.ray.environment import RayEnvironmentManager

    env = SimpleNamespace(id="e", observed_status_json={"resolved_fabric": {"node_bindings": {"h": {"ip": "10.100.0.2"}}}})
    nodes = [SimpleNamespace(node_id="h", observed_json={}),
             SimpleNamespace(node_id="n", observed_json={"binding": {"node_id": "n", "ip": "10.100.0.3"}})]
    RayEnvironmentManager._restore_bindings(env, nodes)
    assert env.observed_status_json["resolved_fabric"]["node_bindings"]["n"]["ip"] == "10.100.0.3"
    assert env.observed_status_json["network"]["node_bindings"]["n"]["ip"] == "10.100.0.3"


@pytest.mark.anyio()
async def test_a_machine_in_another_cluster_is_refused(dbsession: AsyncSession) -> None:
    env, _head, _worker = await _cluster(dbsession)
    other, _other_head, other_worker = await _cluster(dbsession)
    with pytest.raises(MembershipError, match=f"belongs to the cluster {other.name}"):
        await membership.add_members(dbsession, None, env.id, [other_worker.id])


@pytest.mark.anyio()
async def test_a_heartbeat_does_not_undo_drain_or_maintenance(dbsession: AsyncSession) -> None:
    node = await _machine(dbsession, "192.0.2.49")
    dao = NodeControlDAO(dbsession)
    await dao.set_node_draining(node=node, enabled=True)
    await dao.update_node_heartbeat(node, status="healthy")
    assert node.status == "draining"
    node.maintenance_mode = True
    await dao.update_node_heartbeat(node, status="healthy")
    assert node.status == "maintenance"
    await dao.update_node_heartbeat(node, status="offline")
    assert node.status == "offline", "a machine that went away still reads offline"


@pytest.mark.anyio()
async def test_the_plain_member_removal_refuses_a_machine_the_cluster_runs_on(dbsession: AsyncSession) -> None:
    from faden_backend.services.inference.service import ConflictError, EnvironmentService

    env, _head, worker = await _cluster(dbsession)
    with pytest.raises(ConflictError, match="moves its model copies"):
        await EnvironmentService(dbsession).remove_node(env.id, worker.id)
