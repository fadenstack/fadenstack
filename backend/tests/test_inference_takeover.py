"""Taking over a Ray cluster the machines still run, after the server lost its own record of it.

The cluster in these tests is the DGX pair's as the agent described it, read
from Ray (2.58) on the running cluster: two machines on a RoCE network, and
qwen-chat -- whose rebuilt configuration the running cluster confirmed equal.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from faden_backend.db.models.inference import (
    DeploymentPhase,
    EnvironmentStatus,
    InferenceControlPlane,
    InferenceDeployment,
    InferenceEnvironment,
    InferenceEnvironmentNode,
)
from faden_backend.db.models.node_control import InfraNode, NodeCommandType
from faden_backend.services.inference import takeover
from faden_backend.services.inference.drivers.ray.compiler import compile_deployment
from faden_backend.services.inference.drivers.ray.secrets import retrieve_cluster_token, seal_token
from tests.platform_fixtures import DGX_SPARK_PLATFORM

APP = "faden-e783c0c2-cde1-4385-9d2e-08ea4bd2a52e"
SOURCE = "/root/.cache/huggingface/models--Qwen--Qwen2.5-0.5B-Instruct/snapshots/7ae557604adf67be50417f59c2c2f167def9a775"
#: qwen-chat's LLMConfig, as the agent read it from the DGX pair's cluster.
RUNNING = {
    "model_loading_config": {"model_id": "Qwen2.5-0.5B-Instruct", "model_source": SOURCE, "tokenizer_source": None},
    "llm_engine": "vLLM",
    "engine_kwargs": {"revision": "main", "kv_cache_metrics": True, "tool_call_parser": "hermes",
                      "gpu_memory_utilization": 0.8, "enable_auto_tool_choice": True},
    "deployment_config": {"num_replicas": 1, "logging_config": {"encoding": "JSON", "enable_access_log": False}},
    "placement_group_config": None,
    "accelerator_type": None,
    "runtime_env": None,
}


def _fabric(ip: str, cidr: str, interface: str, link: str, gbps: float, *, default: bool = False) -> dict[str, Any]:
    return {"ip": ip, "mtu": 1500, "cidr": cidr, "is_up": True, "netmask": "255.255.255.0", "interface": interface,
            "link_type": link, "operstate": "up", "is_virtual": False, "speed_gbps": gbps,
            "speed_mbps": int(gbps * 1000), "pci_address": None, "rdma_device": "rocep1s0f1" if link == "roce" else None,
            "has_default_route": default}


def _machine(name: str, host: str, roce: str, roce2: str) -> InfraNode:
    """A DGX Spark as it reports itself: management, and two RoCE networks."""
    network = {"fabrics": [
        _fabric(roce2, "10.100.1.0/24", "enP2p1s0f1np1", "roce", 200.0),
        _fabric(host, "192.0.2.0/24", "enP7s7", "ethernet", 1.0, default=True),
        _fabric(roce, "10.100.0.0/24", "enp1s0f1np1", "roce", 200.0),
    ]}
    return InfraNode(agent_id=f"{name}-{uuid.uuid4().hex[:6]}", host=host, status="healthy",
                     capabilities_json={**DGX_SPARK_PLATFORM, "network": network})


def _doc(*, apps: list[dict[str, Any]] | None = None, extra_nodes: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """The cluster as DESCRIBE_RAY_CLUSTER answers (the DGX pair's)."""
    return {
        "attached": True, "ray_version": "2.58.0", "gcs_address": "10.100.0.2:6379", "errors": [],
        "container": {"running": True, "image": "faden/ray-vllm-gb10:ray2.58-vllm0.29.0"},
        "nodes": [
            {"node_id": "ray-head", "ip": "10.100.0.2", "hostname": "gpu-01", "alive": True, "is_head": True, "gpus": 1.0},
            {"node_id": "ray-worker", "ip": "10.100.0.1", "hostname": "gpu-02", "alive": True, "is_head": False, "gpus": 1.0},
            # Ray keeps records of nodes long gone.
            {"node_id": "ray-old", "ip": "10.100.0.1", "hostname": "gpu-02", "alive": False, "is_head": False, "gpus": 0.0},
            *(extra_nodes or []),
        ],
        "apps": apps if apps is not None else [{
            "name": APP, "route_prefix": f"/{APP}", "status": "RUNNING",
            "deployments": [{"name": "LLMServer:Qwen2_5-0_5B-Instruct", "status": "HEALTHY", "running_replicas": 1},
                            {"name": "OpenAiIngress", "status": "HEALTHY", "running_replicas": 1}],
            "llm_configs": [RUNNING],
        }],
    }


class _Machine:
    """What the head machine answers to DESCRIBE_RAY_CLUSTER."""

    def __init__(self, doc: dict[str, Any], *, equal: bool = True, token: str | None = "cluster-tok3n") -> None:
        self.doc, self.equal, self.token = doc, equal, token
        self.asked: list[dict[str, Any]] = []

    async def describe_cluster(self, *, node_id: Any, verify: dict | None = None,
                               hand_over_token: bool = False, budget_sec: float | None = None) -> dict[str, Any]:
        self.asked.append({"verify": verify, "hand_over_token": hand_over_token})
        doc = {**self.doc, "apps": [dict(a) for a in self.doc["apps"]]}
        if verify:
            for app in doc["apps"]:
                if app["name"] in verify:
                    app["verify"] = ({"equal": True, "diff": []} if self.equal else {"equal": False, "diff": [
                        {"path": "llm_configs.0.engine_kwargs.tool_call_parser", "running": "hermes", "candidate": "x"}]})
        if hand_over_token and self.token:
            doc["cluster_token_sealed"] = seal_token(self.token)  # as the backend recorded it
        return doc

    #: What MODEL_TLS_ROUTE answers: the agent's ensure_route, or None when it could not.
    route_answer: dict[str, Any] | None = None
    routes: list[tuple[int, int | None]]

    async def model_tls_route(self, *, node_id: Any, public_port: int, internal_port: int | None = None,
                              remove: bool = False, budget_sec: float | None = None) -> dict[str, Any] | None:
        self.routes = [*getattr(self, "routes", []), (public_port, internal_port)]
        return self.route_answer


@pytest.fixture()
async def pair(dbsession: AsyncSession) -> tuple[InfraNode, InfraNode]:
    head = _machine("gpu-01", "192.0.2.71", "10.100.0.2", "10.100.1.2")
    worker = _machine("gpu-02", "192.0.2.49", "10.100.0.1", "10.100.1.1")
    dbsession.add_all([head, worker])
    await dbsession.commit()
    return head, worker


def _answering(monkeypatch: pytest.MonkeyPatch, machine: _Machine) -> _Machine:
    monkeypatch.setattr(takeover, "_client", lambda gateway: machine)
    return machine


# ── Rebuilding a deployment from what runs ────────────────────────


def test_the_dgx_config_rebuilds_into_the_spec_it_came_from() -> None:
    recovered = takeover.recover_deployment({"name": APP, "llm_configs": [RUNNING]}, alias="qwen2.5-0.5b-instruct")
    assert recovered is not None
    assert recovered.deployment_id == "e783c0c2-cde1-4385-9d2e-08ea4bd2a52e"
    assert recovered.hf_repo_id == "Qwen/Qwen2.5-0.5B-Instruct"
    assert recovered.spec["artifacts"] == {"source": "local_path", "root_path": SOURCE}
    assert recovered.spec["engine"]["config"]["tool_call_parser"] == "hermes"
    assert recovered.notes == []
    args = compile_deployment(spec_data=recovered.spec, model_display_name="Qwen2.5-0.5B-Instruct",
                              model_source="huggingface", hf_repo_id=recovered.hf_repo_id)
    compiled = args["llm_configs"][0]
    assert compiled["model_loading_config"] == {"model_id": "Qwen2.5-0.5B-Instruct", "model_source": SOURCE}
    assert compiled["engine_kwargs"] == RUNNING["engine_kwargs"]
    assert compiled["deployment_config"] == RUNNING["deployment_config"]


_BASE = {"api_version": "inference.fadenstack.com/v1alpha1", "engine": {"name": "vllm", "config": {}},
         "artifacts": {"source": "local_path", "root_path": "/models/org/m"}, "service": {"path": "/v1"}}


@pytest.mark.parametrize("spec", [
    {"scale": {"replicas": 1}, "resources": {"replica": {"gpus": 1}},
     "engine": {"name": "vllm", "config": {"tool_call_parser": "hermes", "enable_auto_tool_choice": True}}},
    {"scale": {"replicas": 2}, "topology": {"tensor_parallel_size": 2}, "resources": {"replica": {"gpus": 2}}},
    {"scale": {"autoscale": {"min_replicas": 1, "max_replicas": 3, "scale_up_timeout": 30, "scale_down_timeout": 300}},
     "resources": {"replica": {"gpus": 1}}},
    {"scale": {"replicas": 1}, "resources": {"replica": {"gpus": 0.5}}},
    {"scale": {"replicas": 1}, "resources": {"replica": {"gpus": 1, "cpu": 4}}},
    {"scale": {"replicas": 1}, "topology": {"tensor_parallel_size": 2, "nodes": 2}, "resources": {"replica": {"gpus": 2}}},
    {"scale": {"replicas": 1}, "topology": {"tensor_parallel_size": 2, "pipeline_parallel_size": 2},
     "resources": {"replica": {"gpus": 4}}},
    {"scale": {"autoscale": {"min_replicas": 1, "max_replicas": 2}}, "resources": {"replica": {"gpus": 1}},
     "extensions": {"ray": {"target_ongoing_requests": 8}}},
], ids=["tools", "tp2", "autoscale", "half-gpu", "cpu", "tp2-2-nodes", "tp2-pp2", "autoscale-target"])
def test_what_faden_deploys_compiles_back_to_itself(spec: dict[str, Any]) -> None:
    """The inverse holds for what Fadenstack itself emits: compile, rebuild, compile again."""
    first = compile_deployment(spec_data={**_BASE, **spec}, model_display_name="m", model_source="huggingface")
    rebuilt, _notes = takeover.spec_from_llm_config(first["llm_configs"][0])
    again = compile_deployment(spec_data=rebuilt, model_display_name="m", model_source="huggingface")
    assert again == first


def test_an_app_faden_did_not_deploy_is_not_taken() -> None:
    assert takeover.recover_deployment({"name": "someone-elses-app", "llm_configs": [RUNNING]}) is None
    assert takeover.recover_deployment({"name": APP, "llm_configs": []}) is None


# ── Seeing the cluster ────────────────────────────────────────────


@pytest.mark.anyio
async def test_members_are_matched_by_the_network_ray_knows_them_on(
    dbsession: AsyncSession, pair: tuple[InfraNode, InfraNode],
) -> None:
    head, worker = pair
    seen = takeover.view(_doc(), machines=[head, worker], members_elsewhere=set(), existing_deployments=set())
    assert seen["can_take_over"] is True, seen["blockers"]
    assert [(m["name"], m["role"], m["ip"]) for m in seen["members"]] == [
        (head.agent_id, "head", "10.100.0.2"), (worker.agent_id, "worker", "10.100.0.1")]
    assert seen["apps"][0]["model_id"] == "Qwen2.5-0.5B-Instruct" and seen["apps"][0]["copies"] == 1


@pytest.mark.anyio
async def test_what_stops_a_takeover_is_said(dbsession: AsyncSession, pair: tuple[InfraNode, InfraNode]) -> None:
    head, worker = pair
    stranger = {"node_id": "ray-x", "ip": "10.100.0.9", "hostname": "spark-9", "alive": True, "is_head": False}
    seen = takeover.view(_doc(extra_nodes=[stranger]), machines=[head, worker],
                         members_elsewhere={worker.id}, existing_deployments={"e783c0c2-cde1-4385-9d2e-08ea4bd2a52e"})
    assert seen["can_take_over"] is False
    text = " ".join(seen["blockers"])
    assert "spark-9 is in the cluster but not in this fleet" in text
    assert f"{worker.agent_id} already belong" in text
    assert "already has the deployment of Qwen2.5-0.5B-Instruct" in text


@pytest.mark.anyio
async def test_found_clusters_are_listed_once_and_silent_machines_apart(
    dbsession: AsyncSession, pair: tuple[InfraNode, InfraNode], monkeypatch: pytest.MonkeyPatch,
) -> None:
    from faden_backend.db.dao.node_control_dao import NodeControlDAO

    head, worker = pair
    silent = InfraNode(agent_id="old-agent", host="192.0.2.50", status="healthy")
    idle = InfraNode(agent_id="no-runtime", host="192.0.2.51", status="healthy")
    dbsession.add_all([silent, idle])
    await dbsession.flush()
    dao = NodeControlDAO(dbsession)
    for node, running in ((head, True), (worker, True), (silent, True), (idle, False)):
        await dao.upsert_inventory_snapshot(node_id=node.id, inventory_json={"ray_runtime": {"running": running}},
                                            utilization_json={})
    await dbsession.commit()

    asked: list[Any] = []

    class _Fleet:
        async def describe_cluster(self, *, node_id: Any, **_kw: Any) -> dict[str, Any] | None:
            asked.append(node_id)
            return None if node_id == silent.id else _doc()

    monkeypatch.setattr(takeover, "_client", lambda gateway: _Fleet())
    found = await takeover.find(dbsession, None)

    assert set(asked) == {head.id, worker.id, silent.id}, "only machines that run the runtime are asked"
    assert len(found["clusters"]) == 1, "both members describe the same cluster"
    assert found["clusters"][0]["can_take_over"] is True
    assert [u["name"] for u in found["unreadable"]] == ["old-agent"]
    assert "0.1.12" in found["unreadable"][0]["error"]


# ── Taking it over ────────────────────────────────────────────────


@pytest.mark.anyio
async def test_the_cluster_and_its_model_are_recorded_as_they_run(
    dbsession: AsyncSession, pair: tuple[InfraNode, InfraNode], monkeypatch: pytest.MonkeyPatch,
) -> None:
    head, worker = pair
    machine = _answering(monkeypatch, _Machine(_doc()))

    result = await takeover.take_over(dbsession, None, node_id=head.id, name="dgx-pair",
                                      aliases={APP: "qwen2.5-0.5b-instruct"})

    env = (await dbsession.execute(select(InferenceEnvironment).where(InferenceEnvironment.name == "dgx-pair"))).scalar_one()
    assert env.status == EnvironmentStatus.READY.value and env.head_node_id == head.id
    assert env.observed_status_json["converged_generation"] == env.generation, "only health-checked from now on"
    bindings = env.observed_status_json["resolved_fabric"]["node_bindings"]
    assert {bindings[str(head.id)]["ip"], bindings[str(worker.id)]["ip"]} == {"10.100.0.2", "10.100.0.1"}, (
        "the RoCE network Ray runs on, not the other one or the management network")
    members = (await dbsession.execute(select(InferenceEnvironmentNode).where(
        InferenceEnvironmentNode.environment_id == env.id))).scalars().all()
    assert {(m.node_id, m.role) for m in members} == {(head.id, "head"), (worker.id, "worker")}
    assert all(m.compute_pool_id for m in members)

    dep = await dbsession.get(InferenceDeployment, uuid.UUID("e783c0c2-cde1-4385-9d2e-08ea4bd2a52e"))
    assert dep is not None and dep.environment_id == env.id, "the app is named after it: the id is kept"
    assert dep.phase == DeploymentPhase.RUNNING.value
    assert dep.spec_json["service"]["alias"] == "qwen2.5-0.5b-instruct"
    assert dep.observed_status_json["applied_head"] == "ray-head"
    assert dep.observed_status_json["applied_shape_hash"], "a later copy-count change is compared with it"
    assert "external_scaler" not in dep.observed_status_json["last_run"], "deployed without it: scaling redeploys"
    plane = await dbsession.get(InferenceControlPlane, env.control_plane_id)
    assert await retrieve_cluster_token(dbsession, plane.credential_ref) == "cluster-tok3n"
    assert machine.asked[-1]["hand_over_token"] is True and APP in machine.asked[-1]["verify"]
    assert result["deployments"][0]["alias"] == "qwen2.5-0.5b-instruct"


@pytest.mark.anyio
async def test_a_model_that_would_restart_stops_the_takeover_and_nothing_is_recorded(
    dbsession: AsyncSession, pair: tuple[InfraNode, InfraNode], monkeypatch: pytest.MonkeyPatch,
) -> None:
    head, _worker = pair
    _answering(monkeypatch, _Machine(_doc(), equal=False))
    with pytest.raises(takeover.TakeoverError, match="would restart Qwen2.5-0.5B-Instruct.*tool_call_parser"):
        await takeover.take_over(dbsession, None, node_id=head.id, name="dgx-pair")
    assert (await dbsession.execute(select(InferenceEnvironment).where(InferenceEnvironment.name == "dgx-pair"))).scalar_one_or_none() is None
    assert await dbsession.get(InferenceDeployment, uuid.UUID("e783c0c2-cde1-4385-9d2e-08ea4bd2a52e")) is None


@pytest.mark.anyio
async def test_no_token_no_takeover(
    dbsession: AsyncSession, pair: tuple[InfraNode, InfraNode], monkeypatch: pytest.MonkeyPatch,
) -> None:
    head, _worker = pair
    _answering(monkeypatch, _Machine(_doc(), token=None))
    with pytest.raises(takeover.TakeoverError, match="token"):
        await takeover.take_over(dbsession, None, node_id=head.id, name="dgx-pair")
    assert (await dbsession.execute(select(InferenceEnvironment).where(InferenceEnvironment.name == "dgx-pair"))).scalar_one_or_none() is None


@pytest.mark.anyio
async def test_after_the_takeover_the_reconciler_restarts_nothing(
    dbsession: AsyncSession, pair: tuple[InfraNode, InfraNode], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The point of it all: the next pass observes, and neither re-applies the app nor copies the model."""
    from tests.test_inference_deployment_preparation import _FakeNodeControlService, _make_serve_status

    from faden_backend.db.dao.inference_dao import EndpointDAO
    from faden_backend.db.models.inference import EndpointStatus
    from faden_backend.services.inference.drivers.ray.client import _parse_serve_status
    from faden_backend.services.inference.drivers.ray.deployment import RayDeploymentManager

    head, _worker = pair
    _answering(monkeypatch, _Machine(_doc()))
    await takeover.take_over(dbsession, None, node_id=head.id, name="dgx-pair", aliases={APP: "qwen2.5-0.5b-instruct"})
    dep = await dbsession.get(InferenceDeployment, uuid.UUID("e783c0c2-cde1-4385-9d2e-08ea4bd2a52e"))

    manager = RayDeploymentManager()

    async def serving(*args: Any, **kwargs: Any) -> Any:
        return _parse_serve_status(_make_serve_status(APP, status="RUNNING", ready=1))

    monkeypatch.setattr(manager, "_probe_serve", serving)
    control = _FakeNodeControlService()
    await manager.reconcile_deployment(dbsession, dep, node_control=control)

    issued = [c["command_type"] for c in control.issued]
    assert NodeCommandType.RUN_SERVE_APP.value not in issued, issued
    assert NodeCommandType.SYNC_MODEL.value not in issued, issued
    # It runs with settings only a superuser may set (a revision, a model
    # outside the store), and a takeover approves nothing: it serves on, and
    # says so, until a superuser saves it (engine_guard.approve_spec).
    assert dep.phase == DeploymentPhase.DEGRADED.value, dep.phase_message
    assert dep.observed_status_json["observation"]["unapproved"] == ["artifacts.root_path", "engine.config.revision"]
    endpoints = await EndpointDAO(dbsession).list_for_deployment(dep.id)
    assert [(e.name, e.status) for e in endpoints] == [("openai", EndpointStatus.PUBLISHED.value)]
    assert endpoints[0].address.endswith(f":8000/{APP}"), endpoints[0].address


@pytest.mark.anyio
async def test_the_token_is_sealed_before_the_command_result_is_stored(dbsession: AsyncSession) -> None:
    from faden_backend.db.dao.node_control_dao import NodeControlDAO
    from faden_backend.services.inference.drivers.ray.secrets import unseal_token
    from faden_backend.services.nodes.service import NodeControlService

    node = InfraNode(agent_id=f"a-{uuid.uuid4().hex[:6]}", host="10.0.0.1", status="healthy")
    dbsession.add(node)
    await dbsession.commit()
    dao = NodeControlDAO(dbsession)
    service = NodeControlService(dao, pepper="p", enrollment_ttl_minutes=10, default_command_timeout_sec=60)
    cmd = await dao.create_command(node_id=node.id, command_type=NodeCommandType.DESCRIBE_RAY_CLUSTER.value,
                                   payload_json={"hand_over_token": True}, idempotency_key=uuid.uuid4().hex,
                                   issued_by=None, correlation_id=None, timeout_sec=60)
    await dbsession.commit()

    await service.record_command_result(node_id=node.id, command_id=cmd.id, payload={
        "success": True, "result": {"attached": True, "cluster_token": "plain-secret"}})
    await dbsession.commit()

    stored = await dao.get_command(cmd.id)
    assert "cluster_token" not in stored.result_json
    assert unseal_token(stored.result_json["cluster_token_sealed"]) == "plain-secret"
    events = await dao.list_command_events(command_id=cmd.id)
    assert "plain-secret" not in str([e.payload_json for e in events])

    # Delivered twice (seen live): the agent answers the second delivery from
    # its result store, which does not keep the token. The first result stands.
    await service.record_command_result(node_id=node.id, command_id=cmd.id, payload={
        "success": True, "result": {"attached": True, "replayed": True}})
    await dbsession.commit()
    await dbsession.refresh(stored)
    assert unseal_token(stored.result_json["cluster_token_sealed"]) == "plain-secret"
    assert (await dao.list_command_events(command_id=cmd.id))[-1].phase == "duplicate"


# ── Models a managed cluster runs that no deployment here owns ──────────

STRAY = "faden-a34b195a-d92a-4bc8-9d74-6b7aa7919b4a"
STRAY_SOURCE = "/root/.cache/huggingface/models--Qwen--Qwen3-0.6B/snapshots/c1899de289a04d12100db370d81485cdf75e47ca"


def _stray_app() -> dict[str, Any]:
    """The app the release VM's DGX pair ran for a day after its deployment was deleted."""
    config = {**RUNNING, "model_loading_config": {
        "model_id": "Qwen3-0.6B", "model_source": STRAY_SOURCE, "tokenizer_source": None}}
    return {
        "name": STRAY, "route_prefix": f"/{STRAY}", "status": "RUNNING",
        "deployments": [{"name": "LLMServer:Qwen3-0_6B", "status": "HEALTHY", "running_replicas": 1},
                        {"name": "OpenAiIngress", "status": "HEALTHY", "running_replicas": 1}],
        "llm_configs": [config],
    }


async def _managed_pair(dbsession: AsyncSession, head: InfraNode, monkeypatch: pytest.MonkeyPatch) -> InferenceEnvironment:
    """dgx-pair, managed here with qwen-chat, as the release VM has it."""
    _answering(monkeypatch, _Machine(_doc()))
    await takeover.take_over(dbsession, None, node_id=head.id, name="dgx-pair", aliases={APP: "qwen-chat"})
    return (await dbsession.execute(select(InferenceEnvironment).where(InferenceEnvironment.name == "dgx-pair"))).scalar_one()


def _both() -> dict[str, Any]:
    return _doc(apps=[*_doc()["apps"], _stray_app()])


@pytest.mark.anyio
async def test_a_managed_clusters_stray_model_is_listed(
    dbsession: AsyncSession, pair: tuple[InfraNode, InfraNode], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding clusters never looks at a managed cluster's machines: this model was invisible."""
    head, _worker = pair
    env = await _managed_pair(dbsession, head, monkeypatch)
    _answering(monkeypatch, _Machine(_both()))

    found = await takeover.stray_models(dbsession, None, env.id)

    assert [m["app_name"] for m in found["models"]] == [STRAY], "qwen-chat has its deployment; only the stray is listed"
    assert found["models"][0]["model_id"] == "Qwen3-0.6B" and found["models"][0]["running_copies"] == 1


@pytest.mark.anyio
async def test_a_stray_model_is_taken_over_into_its_cluster_as_it_runs(
    dbsession: AsyncSession, pair: tuple[InfraNode, InfraNode], monkeypatch: pytest.MonkeyPatch,
) -> None:
    head, _worker = pair
    env = await _managed_pair(dbsession, head, monkeypatch)
    machine = _answering(monkeypatch, _Machine(_both()))

    result = await takeover.take_over_models(
        dbsession, None, environment_id=env.id, app_names=[STRAY], aliases={STRAY: "qwen3-0.6b"},
    )

    dep = await dbsession.get(InferenceDeployment, uuid.UUID(STRAY.removeprefix("faden-")))
    assert dep is not None and dep.environment_id == env.id, "into the cluster it runs on, under its own id"
    assert dep.phase == DeploymentPhase.RUNNING.value and dep.generation == dep.observed_generation
    assert dep.observed_status_json["applied_head"] == "ray-head", "recorded as applied: nothing restarts"
    assert dep.spec_json["service"]["alias"] == "qwen3-0.6b"
    assert STRAY in machine.asked[-1]["verify"] and machine.asked[-1]["hand_over_token"] is False, (
        "checked against what runs; the cluster's token is already here")
    assert result["deployments"][0]["deployment_id"] == STRAY.removeprefix("faden-")
    assert (await takeover.stray_models(dbsession, None, env.id))["models"] == [], "and it is no longer a stray"


@pytest.mark.anyio
async def test_a_stray_model_that_would_restart_is_not_taken(
    dbsession: AsyncSession, pair: tuple[InfraNode, InfraNode], monkeypatch: pytest.MonkeyPatch,
) -> None:
    head, _worker = pair
    env = await _managed_pair(dbsession, head, monkeypatch)
    _answering(monkeypatch, _Machine(_both(), equal=False))
    with pytest.raises(takeover.TakeoverError, match=r"would restart Qwen3-0\.6B"):
        await takeover.take_over_models(dbsession, None, environment_id=env.id, app_names=[STRAY])
    assert await dbsession.get(InferenceDeployment, uuid.UUID(STRAY.removeprefix("faden-"))) is None


@pytest.mark.anyio
async def test_only_a_stray_model_of_fadenstacks_can_be_taken(
    dbsession: AsyncSession, pair: tuple[InfraNode, InfraNode], monkeypatch: pytest.MonkeyPatch,
) -> None:
    head, _worker = pair
    env = await _managed_pair(dbsession, head, monkeypatch)
    _answering(monkeypatch, _Machine(_both()))
    with pytest.raises(takeover.TakeoverError, match=r"runs no model of Fadenstack's called someone-elses-app"):
        await takeover.take_over_models(dbsession, None, environment_id=env.id, app_names=["someone-elses-app"])
    with pytest.raises(takeover.TakeoverError, match="already has its deployment"):
        await takeover.take_over_models(dbsession, None, environment_id=env.id, app_names=[APP])


class _Gateway:
    """The command channel to the machines: records what is issued."""

    def __init__(self) -> None:
        self.issued: list[dict[str, Any]] = []

    async def issue(self, **kwargs: Any) -> Any:
        self.issued.append(kwargs)
        return None


@pytest.mark.anyio
async def test_a_stray_model_is_removed_on_the_head(
    dbsession: AsyncSession, pair: tuple[InfraNode, InfraNode], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """What deleting its deployment would have done: its app is deleted on the cluster's head."""
    head, _worker = pair
    env = await _managed_pair(dbsession, head, monkeypatch)
    _answering(monkeypatch, _Machine(_both()))
    gateway = _Gateway()

    result = await takeover.remove_stray_models(dbsession, gateway, environment_id=env.id, app_names=[STRAY])

    assert result["removing"] == [STRAY]
    [command] = gateway.issued
    assert command["node_id"] == env.head_node_id
    assert command["command_type"] == NodeCommandType.DELETE_SERVE_APP.value
    assert command["payload"]["app_name"] == STRAY
    assert command["idempotency_key"] == f"inference-deployment:delete:{STRAY}:{env.head_node_id}", (
        "the key a deployment's own teardown uses: a remove while one is on its way joins it")


@pytest.mark.anyio
async def test_only_a_stray_model_of_fadenstacks_can_be_removed(
    dbsession: AsyncSession, pair: tuple[InfraNode, InfraNode], monkeypatch: pytest.MonkeyPatch,
) -> None:
    head, _worker = pair
    env = await _managed_pair(dbsession, head, monkeypatch)
    _answering(monkeypatch, _Machine(_both()))
    gateway = _Gateway()
    with pytest.raises(takeover.TakeoverError, match=r"runs no model of Fadenstack's called someone-elses-app"):
        await takeover.remove_stray_models(dbsession, gateway, environment_id=env.id, app_names=["someone-elses-app"])
    with pytest.raises(takeover.TakeoverError, match="delete the deployment instead"):
        await takeover.remove_stray_models(dbsession, gateway, environment_id=env.id, app_names=[STRAY, APP])
    not_running = f"faden-{uuid.uuid4()}"
    with pytest.raises(takeover.TakeoverError, match="runs no model of Fadenstack's called"):
        await takeover.remove_stray_models(dbsession, gateway, environment_id=env.id, app_names=[not_running])
    assert gateway.issued == [], "nothing is sent unless every one named checks out"


def test_stray_apps_are_fadenstacks_own_that_no_deployment_owns() -> None:
    owned = {APP.removeprefix("faden-")}
    leaving = f"faden-{uuid.uuid4()}"
    serve = {"available": True, "apps": {
        APP: {"status": "RUNNING"},
        STRAY: {"status": "RUNNING"},
        "someone-elses-app": {"status": "RUNNING"},
        # Its deployment was purged a moment ago; Serve is taking it down.
        leaving: {"status": "DELETING"},
    }}
    assert takeover.stray_app_names(serve, owned) == [STRAY]
    # The agent's host path wraps the same fields.
    assert takeover.stray_app_names({"alive": True, "serve": serve}, owned) == [STRAY]
    assert takeover.stray_app_names(None, owned) == []


@pytest.mark.anyio
async def test_the_note_carries_the_snapshot_it_was_made_from(
    dbsession: AsyncSession, pair: tuple[InfraNode, InfraNode], monkeypatch: pytest.MonkeyPatch,
) -> None:
    head, _worker = pair
    env = await _managed_pair(dbsession, head, monkeypatch)
    at = "2026-11-13T12:00:00+00:00"
    env.observed_status_json = {**(env.observed_status_json or {}), "cluster_observed_at": at}
    serve = {"available": True, "apps": {APP: {"status": "RUNNING"}, STRAY: {"status": "RUNNING"}}}

    await takeover.note_stray_apps(dbsession, env, serve)
    assert env.observed_status_json["stray_apps"] == {"at": at, "apps": [STRAY]}

    await takeover.note_stray_apps(dbsession, env, None)
    assert env.observed_status_json["stray_apps"]["apps"] == [STRAY], "a look without Serve keeps the note"



@pytest.mark.anyio
async def test_a_model_deployed_with_the_external_scaler_keeps_scaling_in_place(
    dbsession: AsyncSession, pair: tuple[InfraNode, InfraNode], monkeypatch: pytest.MonkeyPatch,
) -> None:
    head, _worker = pair
    doc = _doc()
    doc["apps"][0]["external_scaler"] = True
    _answering(monkeypatch, _Machine(doc))

    await takeover.take_over(dbsession, None, node_id=head.id, name="dgx-pair", aliases={APP: "qwen2.5-0.5b-instruct"})

    dep = await dbsession.get(InferenceDeployment, uuid.UUID("e783c0c2-cde1-4385-9d2e-08ea4bd2a52e"))
    assert dep.observed_status_json["last_run"]["external_scaler"] is True
    assert dep.observed_status_json["observation"]["run"]["route_prefix"] == f"/{APP}"


# ── How the taken-over models are reached ─────────────────────────
#
# The DGX pair's cluster served its models behind the head's model-TLS proxy:
# Serve on 127.0.0.1:28000, the proxy on port 8000. Taken over, the model was
# published as http://<head>:8000 -- the proxy's port -- and every chat got
# "400 The plain HTTP request was sent to HTTPS port" (11 October 2026).


def _served(host: str, port: int) -> dict[str, Any]:
    return {**_doc(), "serve": {"running": True, "http_options": {"host": host, "port": port}}}


@pytest.mark.anyio
async def test_models_behind_the_model_tls_proxy_are_recorded_as_such(
    dbsession: AsyncSession, pair: tuple[InfraNode, InfraNode], monkeypatch: pytest.MonkeyPatch,
) -> None:
    head, _ = pair
    machine = _Machine(_served("127.0.0.1", 28000))
    machine.route_answer = {"protected": True, "public_port": 8000, "internal_port": 28000}
    _answering(monkeypatch, machine)

    await takeover.take_over(dbsession, None, node_id=head.id, name="dgx-pair", aliases={APP: "qwen2.5-0.5b-instruct"})

    assert machine.routes == [(8000, 28000)], "the head confirms its proxy serves the models, with this server's certificates"
    dep = await dbsession.get(InferenceDeployment, uuid.UUID("e783c0c2-cde1-4385-9d2e-08ea4bd2a52e"))
    run = dep.observed_status_json["last_run"]
    assert run["model_tls"] == {"protected": True, "public_port": 8000, "internal_port": 28000}, "published as https://"
    assert run["serve_http"] == {"host": "127.0.0.1", "port": 28000}
    env = await dbsession.get(InferenceEnvironment, dep.environment_id)
    assert env.config_json["serve_http_port"] == 8000, "a model deployed here later is published where these are"


@pytest.mark.anyio
async def test_a_proxy_that_does_not_confirm_stops_the_takeover(
    dbsession: AsyncSession, pair: tuple[InfraNode, InfraNode], monkeypatch: pytest.MonkeyPatch,
) -> None:
    head, _ = pair
    _answering(monkeypatch, _Machine(_served("127.0.0.1", 28000)))  # route_answer None: it could not

    with pytest.raises(takeover.TakeoverError, match="model-TLS proxy"):
        await takeover.take_over(dbsession, None, node_id=head.id, name="dgx-pair", aliases={APP: "q"})

    found = await dbsession.execute(select(InferenceEnvironment).where(InferenceEnvironment.name == "dgx-pair"))
    assert found.scalar_one_or_none() is None, "nothing recorded"


@pytest.mark.anyio
async def test_serve_on_the_network_is_recorded_where_it_listens(
    dbsession: AsyncSession, pair: tuple[InfraNode, InfraNode], monkeypatch: pytest.MonkeyPatch,
) -> None:
    head, _ = pair
    machine = _answering(monkeypatch, _Machine(_served("0.0.0.0", 8000)))

    await takeover.take_over(dbsession, None, node_id=head.id, name="dgx-pair", aliases={APP: "qwen2.5-0.5b-instruct"})

    assert not getattr(machine, "routes", []), "no proxy to ask"
    dep = await dbsession.get(InferenceDeployment, uuid.UUID("e783c0c2-cde1-4385-9d2e-08ea4bd2a52e"))
    run = dep.observed_status_json["last_run"]
    assert "model_tls" not in run and run["serve_http"] == {"host": "0.0.0.0", "port": 8000}


@pytest.mark.anyio
async def test_a_watermark_key_is_sealed_in_the_command_and_opened_only_for_the_machine(dbsession: AsyncSession) -> None:
    """The console's command pages (viewer, operator) never show the key; the machine still gets it."""
    from faden_backend.db.dao.node_control_dao import NodeControlDAO
    from faden_backend.services.nodes.service import NodeControlService

    node = InfraNode(agent_id=f"a-{uuid.uuid4().hex[:6]}", host="10.0.0.1", status="healthy")
    dbsession.add(node)
    await dbsession.commit()
    service = NodeControlService(NodeControlDAO(dbsession), pepper="p", enrollment_ttl_minutes=10,
                                 default_command_timeout_sec=60)
    engine = {"max_model_len": 4096, "watermark_config": {"algorithm": "gumbel", "context_width": 4,
                                                          "key": 8314559120734552031}}
    payload = {"app_name": "faden-x", "llm_serving_args": {"llm_configs": [{"engine_kwargs": engine}]}}
    command = await service.issue_command(
        node_id=node.id, command_type=NodeCommandType.RUN_SERVE_APP.value, payload=payload, issued_by=None,
        correlation_id=None, timeout_sec=60, idempotency_key=uuid.uuid4().hex,
    )
    await dbsession.commit()

    assert "8314559120734552031" not in str(command.payload_json), "never stored in plain text"
    shown = service.serialize_command(command)["payload"]["llm_serving_args"]["llm_configs"][0]["engine_kwargs"]
    assert shown["watermark_config"] == {"algorithm": "gumbel", "context_width": 4, "key_sealed": "sealed"}
    timeline = await service.get_command_timeline(command_id=command.id)
    assert "8314559120734552031" not in str(timeline)

    sent = await service.list_commands_for_dispatch(node_id=node.id)
    config = sent[0]["payload"]["llm_serving_args"]["llm_configs"][0]["engine_kwargs"]["watermark_config"]
    assert config == {"algorithm": "gumbel", "context_width": 4, "key": 8314559120734552031}
    assert payload["llm_serving_args"]["llm_configs"][0]["engine_kwargs"]["watermark_config"]["key"] == (
        8314559120734552031
    ), "the caller's document is left as it was"
