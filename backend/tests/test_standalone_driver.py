"""The ``vllm-metal`` driver: one Mac, its native runtime, one engine per deployment.

The agent side (C2) is not here: the commands are answered by a script, and
what is checked is what the backend asks for and how it reads the answers --
the order (start, ready, route, publish; unroute, stop, deleted), the ports
(P public, P+20000 on loopback), the refusals, and that Ray is untouched.
"""

from __future__ import annotations

import hashlib
import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from faden_backend.db.models.inference import (
    DeploymentDesiredState,
    DeploymentPhase,
    EndpointStatus,
    EnvironmentStatus,
    InferenceControlPlane,
    InferenceDeployment,
    InferenceEndpoint,
    InferenceEnvironment,
    InferenceEnvironmentNode,
)
from faden_backend.db.models.llm import LLMModel, ModelSource, ModelStatus
from faden_backend.db.models.node_control import InfraNode, NodeCommandType
from faden_backend.services.inference import reconciliation
from faden_backend.services.inference.bundles import default_bundle_registry
from faden_backend.services.inference.drivers.vllm_metal.commands import NativeCommands, StepOutcome
from faden_backend.services.inference.drivers.vllm_metal.deployment import VllmMetalDeploymentManager
from faden_backend.services.inference.registry import registry
from faden_backend.services.inference.service import (
    ConflictError,
    DeploymentService,
    EnvironmentService,
    _queue_for_reconcile,
)
from faden_backend.settings import settings
from tests.golden.conftest import SealingFakeNodeControl
from tests.test_inference_api import (  # noqa: F401  (fixtures)
    API,
    authed_fapp,
    make_model,
    superuser,
)
from tests.test_native_bundles import GB10, MAC, X86, native_bundle

pytestmark = pytest.mark.anyio()


# ── fixtures ─────────────────────────────────────────────────────────────


@pytest.fixture(autouse=True)
def _mac_runtime(monkeypatch: pytest.MonkeyPatch) -> Any:
    """The catalogue with a certified Mac runtime in it (none is minted in the test tree)."""
    bundle = native_bundle()
    monkeypatch.setitem(default_bundle_registry._bundles, bundle.bundle_id, bundle)  # noqa: SLF001
    return bundle


class Script:
    """Answers NativeCommands.step/ask from a table and records what was asked."""

    def __init__(self) -> None:
        self.steps: dict[str, StepOutcome] = {}
        self.status: dict[str, Any] = {"state": "starting"}
        self.asked: list[tuple[str, str, dict[str, Any]]] = []

    async def step(self, commands: NativeCommands, step: str, *, command_type: str, payload: dict[str, Any], **_: Any) -> StepOutcome:
        self.asked.append((step, command_type, payload))
        commands._record[step] = {"id": str(uuid.uuid4()), "payload": "x", "type": command_type}  # noqa: SLF001
        return self.steps.get(step, StepOutcome("running"))

    async def ask(self, commands: NativeCommands, *, command_type: str, payload: dict[str, Any], **_: Any) -> dict[str, Any] | None:
        self.asked.append(("ask", command_type, payload))
        return self.status

    def types(self) -> list[str]:
        return [t for _, t, _ in self.asked]


@pytest.fixture()
def script(monkeypatch: pytest.MonkeyPatch) -> Script:
    s = Script()

    async def step(self: NativeCommands, step: str, **kw: Any) -> StepOutcome:
        return await s.step(self, step, **kw)

    async def ask(self: NativeCommands, **kw: Any) -> dict[str, Any] | None:
        return await s.ask(self, **kw)

    monkeypatch.setattr(NativeCommands, "step", step)
    monkeypatch.setattr(NativeCommands, "ask", ask)
    return s


async def _node(session: AsyncSession, caps: dict[str, Any], host: str = "10.0.0.9") -> InfraNode:
    node = InfraNode(agent_id=f"mac-{uuid.uuid4().hex[:6]}", host=host, status="healthy", capabilities_json=dict(caps))
    session.add(node)
    await session.flush()
    return node


async def _environment(session: AsyncSession, driver: str = "vllm-metal") -> InferenceEnvironment:
    cp = InferenceControlPlane(name=f"cp-{uuid.uuid4().hex[:6]}", driver=driver)
    session.add(cp)
    await session.flush()
    env = InferenceEnvironment(control_plane_id=cp.id, name=f"env-{uuid.uuid4().hex[:6]}", desired_state="running")
    session.add(env)
    await session.flush()
    return env


async def _member(session: AsyncSession, env: InferenceEnvironment, node: InfraNode) -> None:
    session.add(InferenceEnvironmentNode(environment_id=env.id, node_id=node.id, role="head"))
    await session.flush()


def _spec(**over: Any) -> dict[str, Any]:
    spec = {
        "api_version": "inference.fadenstack.com/v1alpha1",
        "engine": {"name": "vllm", "config": {}},
        "scale": {"replicas": 1},
        "artifacts": {"source": "local_path", "root_path": "/var/db/fadenstack/agent/models/qwen3-0.6b"},
        "service": {"path": "/v1"},
    }
    spec.update(over)
    return spec


async def _deployment(session: AsyncSession, env: InferenceEnvironment, **spec: Any) -> InferenceDeployment:
    model = LLMModel(
        display_name="Qwen/Qwen3-0.6B", source=ModelSource.HUGGINGFACE, status=ModelStatus.AVAILABLE,
        hf_repo_id="Qwen/Qwen3-0.6B", hf_revision="main",
    )
    session.add(model)
    await session.flush()
    dep = InferenceDeployment(environment_id=env.id, model_id=model.id, name=f"dep-{uuid.uuid4().hex[:8]}", spec_json=_spec(**spec))
    session.add(dep)
    await session.flush()
    return dep


class _Ctx:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.node_control = object()
        self.gateway_sync = None
        self.deployments = DeploymentService(session)
        self.environments = EnvironmentService(session)


# ── registration and membership ──────────────────────────────────────────


async def test_the_standalone_driver_is_registered() -> None:
    assert "vllm-metal" in registry.keys()
    driver = registry.get("vllm-metal")()
    assert driver.environment_manager is not None and driver.deployment_manager is not None


async def test_a_standalone_environment_takes_one_capable_mac(dbsession: AsyncSession) -> None:
    env = await _environment(dbsession)
    service = EnvironmentService(dbsession)

    old_agent = await _node(dbsession, {k: v for k, v in MAC.items() if k != "native_runtime"})
    with pytest.raises(ConflictError, match="native model runtime"):
        await service.add_node(env.id, old_agent.id)

    mac = await _node(dbsession, MAC)
    await service.add_node(env.id, mac.id)

    second = await _node(dbsession, MAC, host="10.0.0.10")
    with pytest.raises(ConflictError, match="exactly one machine"):
        await service.add_node(env.id, second.id)


async def test_a_deployment_a_mac_cannot_serve_is_refused_at_once(dbsession: AsyncSession) -> None:
    env = await _environment(dbsession)
    model = LLMModel(display_name="m", source=ModelSource.HUGGINGFACE, status=ModelStatus.AVAILABLE, hf_repo_id="o/m")
    dbsession.add(model)
    await dbsession.flush()
    service = DeploymentService(dbsession)
    service_create = service.create

    async def create(**kw: Any) -> Any:  # a superuser: the model-store path guard is not what this is about
        return await service_create(allow_guarded=True, **kw)

    service.create = create  # type: ignore[method-assign]

    with pytest.raises(ConflictError, match="has no machine yet"):
        await service.create(environment_id=env.id, model_id=model.id, name="a", spec=_spec())

    node = await _node(dbsession, {k: v for k, v in MAC.items() if k != "model_tls_native"})
    await _member(dbsession, env, node)
    with pytest.raises(ConflictError, match="model-TLS proxy"):
        await service.create(environment_id=env.id, model_id=model.id, name="b", spec=_spec())

    node.capabilities_json = {**MAC, "metal": {"recommended_max_working_set_bytes": 40 * 2**30}}
    await dbsession.flush()
    with pytest.raises(ConflictError, match="one copy"):
        await service.create(environment_id=env.id, model_id=model.id, name="c", spec=_spec(scale={"replicas": 2}))
    with pytest.raises(ConflictError, match="asks for"):
        await service.create(
            environment_id=env.id, model_id=model.id, name="d",
            spec=_spec(resources={"replica": {"memory": "64Gi"}}),
        )
    created = await service.create(environment_id=env.id, model_id=model.id, name="e", spec=_spec())
    assert created.id


# ── the environment ──────────────────────────────────────────────────────


async def test_the_environment_is_ready_once_its_runtime_is_staged(
    dbsession: AsyncSession, script: Script, _mac_runtime: Any,
) -> None:
    env = await _environment(dbsession)
    mac = await _node(dbsession, MAC)
    await _member(dbsession, env, mac)
    ctx = _Ctx(dbsession)

    await reconciliation.reconcile_environment(ctx, env)
    assert env.status == EnvironmentStatus.PREPARING
    step, kind, payload = script.asked[0]
    assert (step, kind) == ("stage", NodeCommandType.STAGE_NATIVE_RUNTIME.value)
    assert payload["oci_image"] == "ghcr.io/fadenstack/mac-runtime-arm64"
    assert payload["tag"] == "vllm0.34.0-metal0.34.0-1"
    assert payload["layer_digest"] == _mac_runtime.native.layer_digest
    assert payload["rootfs_digest"] == _mac_runtime.native.rootfs_digest
    # The fixture manifest records no unpacked size: the payload is as before.
    assert "unpacked_size_bytes" not in payload

    script.steps["stage"] = StepOutcome("done", {"staged": True, "runtime_root": "/var/db/fadenstack/runtimes/x"})
    await reconciliation.reconcile_environment(ctx, env)
    assert env.status == EnvironmentStatus.READY
    assert env.head_node_id == mac.id
    member = (await dbsession.execute(select(InferenceEnvironmentNode).where(InferenceEnvironmentNode.environment_id == env.id))).scalar_one()
    assert member.member_status == "alive"


async def test_a_failed_stage_fails_the_environment_with_the_reason(dbsession: AsyncSession, script: Script) -> None:
    env = await _environment(dbsession)
    await _member(dbsession, env, await _node(dbsession, MAC))
    script.steps["stage"] = StepOutcome("failed", {}, "layer digest mismatch")
    await reconciliation.reconcile_environment(_Ctx(dbsession), env)
    assert env.status == EnvironmentStatus.FAILED
    assert "layer digest mismatch" in env.status_message


async def test_a_mac_below_the_minimum_os_fails_the_environment(dbsession: AsyncSession, script: Script) -> None:
    env = await _environment(dbsession)
    await _member(dbsession, env, await _node(dbsession, {**MAC, "os": "macOS-15.6-arm64-arm-64bit"}))
    await reconciliation.reconcile_environment(_Ctx(dbsession), env)
    assert env.status == EnvironmentStatus.FAILED
    assert "No certified native runtime" in env.status_message
    assert script.asked == []


async def test_two_machines_fail_the_environment_with_a_sentence(dbsession: AsyncSession, script: Script) -> None:
    env = await _environment(dbsession)
    for host in ("10.0.0.9", "10.0.0.10"):
        await _member(dbsession, env, await _node(dbsession, MAC, host=host))
    await reconciliation.reconcile_environment(_Ctx(dbsession), env)
    assert env.status == EnvironmentStatus.FAILED
    assert env.status_message == "A standalone environment runs on exactly one machine; remove the others."
    assert script.asked == []


# ── a deployment, start to delete ────────────────────────────────────────


async def _ready_environment(dbsession: AsyncSession) -> tuple[InferenceEnvironment, InfraNode]:
    env = await _environment(dbsession)
    mac = await _node(dbsession, {**MAC, "metal": {"unified_memory_bytes": 64 * 2**30}})
    await _member(dbsession, env, mac)
    env.status = EnvironmentStatus.READY
    await dbsession.flush()
    return env, mac


async def test_mac_start_uses_the_catalogue_runtime(dbsession: AsyncSession) -> None:
    env, _ = await _ready_environment(dbsession)
    dep = await _deployment(dbsession, env)
    agent = SealingFakeNodeControl(
        dbsession,
        results={NodeCommandType.START_NATIVE_WORKER.value: {"pid": 4242, "port": 28100}},
    )
    ctx = _Ctx(dbsession)
    ctx.node_control = agent

    await reconciliation.reconcile_deployment(ctx, dep)

    starts = agent.by_type(NodeCommandType.START_NATIVE_WORKER.value)
    assert len(starts) == 1, dep.phase_message
    assert starts[0].payload_json["bundle_id"] == "faden-native-vllm-metal-darwin-arm64-vllm0.34.0"


async def test_a_refused_setting_is_named_before_the_memory(dbsession: AsyncSession, script: Script) -> None:
    env, _ = await _ready_environment(dbsession)
    dep = await _deployment(
        dbsession, env,
        engine={"name": "vllm", "config": {"quantization": "gptq"}}, resources={"replica": {"memory": "900Gi"}},
    )
    await reconciliation.reconcile_deployment(_Ctx(dbsession), dep)
    assert dep.phase == DeploymentPhase.FAILED.value
    assert "GPTQ" in dep.phase_message and "GiB" not in dep.phase_message


async def test_the_runtime_an_environment_chose_is_used_everywhere(
    authed_fapp: FastAPI, client: AsyncClient, dbsession: AsyncSession, script: Script,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch, _mac_runtime: Any,
) -> None:
    """The stage, the start, the plan and the marketplace's view, where the default would be another runtime."""
    from faden_backend.services.marketplace.hardware import cluster_hardware

    chosen = _mac_runtime.model_copy(update={
        "bundle_id": "mac-preview",
        "certification": _mac_runtime.certification.model_copy(update={"channel": "preview"}),
        "compatibility_matrix": _mac_runtime.compatibility_matrix.model_copy(update={"vllm_version": "0.35.0"}),
    })
    monkeypatch.setitem(default_bundle_registry._bundles, chosen.bundle_id, chosen)  # noqa: SLF001
    env, mac = await _ready_environment(dbsession)
    env.config_json = {"runtime": "mac-preview"}
    dep = await _deployment(dbsession, env)

    await reconciliation.reconcile_deployment(_Ctx(dbsession), dep)
    await reconciliation.reconcile_environment(_Ctx(dbsession), env)
    assert {step: payload["bundle_id"] for step, _, payload in script.asked} == {
        "start": "mac-preview", "stage": "mac-preview",
    }
    plan = await client.post(f"{API}/environments/{env.id}/plan", params={"validate": "false"})
    assert plan.json()["runtime"]["node_results"][str(mac.id)].startswith("mac-preview ")
    assert [c.vllm_version for c in await cluster_hardware(dbsession) if c.name == env.name] == ["0.35.0"]


async def test_mac_deploy_checks_the_vllm_metal_extension_and_ignores_the_old_key(
    authed_fapp: FastAPI, client: AsyncClient, dbsession: AsyncSession,
) -> None:
    env, _ = await _ready_environment(dbsession)
    model_id = await make_model(dbsession)
    await dbsession.commit()
    body = {"environment_id": str(env.id), "model_id": str(model_id), "name": "mac-model"}
    extra_args = ["--trust-remote-code"]
    refused = await client.post(
        f"{API}/deployments",
        json={**body, "spec": _spec(extensions={"vllm-metal": {"extra_args": extra_args}})},
    )
    assert refused.status_code == 409, refused.text
    assert "--trust-remote-code is not allowed on a Mac" in refused.json()["detail"]

    created = await client.post(
        f"{API}/deployments",
        json={**body, "spec": _spec(extensions={"standalone": {"extra_args": extra_args}})},
    )
    assert created.status_code == 201, created.text
    dep = await dbsession.get(InferenceDeployment, uuid.UUID(created.json()["id"]))
    assert dep is not None
    agent = SealingFakeNodeControl(
        dbsession,
        results={NodeCommandType.START_NATIVE_WORKER.value: {"pid": 4242, "port": 28100}},
    )
    ctx = _Ctx(dbsession)
    ctx.node_control = agent

    await reconciliation.reconcile_deployment(ctx, dep)

    starts = agent.by_type(NodeCommandType.START_NATIVE_WORKER.value)
    assert len(starts) == 1, dep.phase_message
    assert starts[0].payload_json["extra_args"] == ["--no-enable-prefix-caching"]


async def test_a_deployment_starts_routes_and_publishes_in_that_order(dbsession: AsyncSession, script: Script) -> None:
    env, mac = await _ready_environment(dbsession)
    dep = await _deployment(dbsession, env)
    ctx = _Ctx(dbsession)

    await reconciliation.reconcile_deployment(ctx, dep)
    assert dep.phase == DeploymentPhase.APPLYING.value
    start = next(p for s, _, p in script.asked if s == "start")
    public = (dep.observed_status_json or {})["native"]["public_port"]
    assert 8100 <= public < 9000
    assert start["port"] == public + 20000
    assert start["host"] == "127.0.0.1"
    assert start["model"]["snapshot_path"] == "/var/db/fadenstack/agent/models/qwen3-0.6b"
    assert start["gpu_memory_utilization"] == 0.8
    assert (dep.observed_status_json or {})["native"]["memory"]["estimated"] is True

    script.steps["start"] = StepOutcome("done", {"pid": 4242, "port": public + 20000})
    await reconciliation.reconcile_deployment(ctx, dep)
    assert dep.phase == DeploymentPhase.APPLYING.value
    assert not any(s == "route" for s, _, _ in script.asked), "no route before the engine is ready"

    script.status = {"state": "ready", "port": public + 20000}
    await reconciliation.reconcile_deployment(ctx, dep)
    route = next(p for s, _, p in script.asked if s == "route")
    assert route == {
        "action": "ensure", "public_port": public, "internal_port": public + 20000,
        "owner": str(dep.id), "generation": dep.generation,
    }
    assert dep.phase == DeploymentPhase.APPLYING.value, "not published before the route is confirmed"

    script.steps["route"] = StepOutcome("done", {"protected": True})
    await reconciliation.reconcile_deployment(ctx, dep)
    assert dep.phase == DeploymentPhase.RUNNING.value
    endpoint = (await dbsession.execute(select(InferenceEndpoint).where(InferenceEndpoint.deployment_id == dep.id))).scalar_one()
    assert endpoint.status == EndpointStatus.PUBLISHED.value
    assert endpoint.published_json["base_url"] == f"https://10.0.0.9:{public}/v1"
    assert endpoint.published_json["machine_tls"] is True
    assert endpoint.published_json["driver"] == "vllm-metal"


async def test_a_model_on_this_host_is_published_at_the_address_containers_dial(
    dbsession: AsyncSession, script: Script, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "this_host_address", "host.docker.internal")
    env, mac = await _ready_environment(dbsession)
    mac.host, mac.labels_json = "127.0.0.1", {"this_host": True}
    dep = await _deployment(dbsession, env)
    script.steps.update(start=StepOutcome("done", {}), route=StepOutcome("done", {}))
    script.status = {"state": "ready"}

    await reconciliation.reconcile_deployment(_Ctx(dbsession), dep)

    public = dep.observed_status_json["native"]["public_port"]
    endpoint = (await dbsession.execute(select(InferenceEndpoint).where(InferenceEndpoint.deployment_id == dep.id))).scalar_one()
    assert endpoint.address == f"https://host.docker.internal:{public}"
    assert endpoint.published_json["base_url"] == f"https://host.docker.internal:{public}/v1"
    assert dep.observed_status_json["observation"]["base_url"] == endpoint.published_json["base_url"]
    assert dep.phase_message == f"Serving on https://127.0.0.1:{public}/v1"


@pytest.mark.parametrize(("known", "token"), [
    ({"port": 9468, "token": True}, "a-token\n"),
    ({"port": 9468}, "a-token"),  # an agent before 0.3.1
    ({"port": 9468, "token": True}, ""),  # an install without one
])
async def test_the_start_carries_the_digest_of_the_metrics_token_for_an_agent_that_asks_for_one(
    dbsession: AsyncSession, script: Script, monkeypatch: pytest.MonkeyPatch, known: dict[str, Any], token: str,
) -> None:
    monkeypatch.setattr(settings, "native_metrics_token", token)
    env, mac = await _ready_environment(dbsession)
    mac.capabilities_json = {**mac.capabilities_json, "native_metrics": known}
    dep = await _deployment(dbsession, env)

    await reconciliation.reconcile_deployment(_Ctx(dbsession), dep)

    start = next(p for s, _, p in script.asked if s == "start")
    assert "a-token" not in str(start), "never the token itself"
    if not known.get("token"):
        assert "metrics_token_sha256" not in start
    elif token:
        assert start["metrics_token_sha256"] == hashlib.sha256(b"a-token").hexdigest()
    else:
        assert start["metrics_token_sha256"] == "0" * 64, "closed, not open to all"
        assert start["metrics_token_sha256"] != hashlib.sha256(b"").hexdigest()


async def test_a_running_model_keeps_its_share_when_the_budget_shrinks(
    dbsession: AsyncSession, script: Script, monkeypatch: pytest.MonkeyPatch,
) -> None:
    env, mac = await _ready_environment(dbsession)
    mac.host, mac.labels_json = "127.0.0.1", {"this_host": True}
    dep = await _deployment(dbsession, env)
    ctx = _Ctx(dbsession)
    script.steps.update(start=StepOutcome("done", {}), route=StepOutcome("done", {}))
    script.status = {"state": "ready"}
    await reconciliation.reconcile_deployment(ctx, dep)
    first = next(p for s, _, p in script.asked if s == "start")
    assert dep.observed_status_json["native"]["memory"]["generation"] == dep.generation

    monkeypatch.setattr(settings, "model_memory_bytes", 10 * 2**30)
    script.asked.clear()
    _queue_for_reconcile(dep)  # the periodic health check
    await reconciliation.reconcile_deployment(ctx, dep)

    assert next(p for s, _, p in script.asked if s == "start") == first
    assert dep.phase == DeploymentPhase.RUNNING.value


async def test_a_share_admitted_on_another_mac_is_checked_again(
    dbsession: AsyncSession, script: Script, monkeypatch: pytest.MonkeyPatch,
) -> None:
    env, mac = await _ready_environment(dbsession)
    mac.host, mac.labels_json = "127.0.0.1", {"this_host": True}
    dep = await _deployment(dbsession, env, engine={"name": "vllm", "config": {"gpu_memory_utilization": 0.5}})
    ctx = _Ctx(dbsession)
    script.steps.update(start=StepOutcome("done", {}), route=StepOutcome("done", {}))
    script.status = {"state": "ready"}
    await reconciliation.reconcile_deployment(ctx, dep)
    observed = dep.observed_status_json
    assert observed["native"]["memory"]["node_id"] == str(mac.id)

    other = {**observed["native"]["memory"], "node_id": str(uuid.uuid4())}
    dep.observed_status_json = {**observed, "native": {**observed["native"], "memory": other}}
    monkeypatch.setattr(settings, "model_memory_bytes", 10 * 2**30)
    _queue_for_reconcile(dep)
    await reconciliation.reconcile_deployment(ctx, dep)

    assert dep.phase == DeploymentPhase.FAILED.value


async def test_a_new_generation_is_checked_against_the_budget_again(
    dbsession: AsyncSession, script: Script, monkeypatch: pytest.MonkeyPatch,
) -> None:
    env, mac = await _ready_environment(dbsession)
    mac.host, mac.labels_json = "127.0.0.1", {"this_host": True}
    dep = await _deployment(dbsession, env, engine={"name": "vllm", "config": {"gpu_memory_utilization": 0.5}})
    ctx = _Ctx(dbsession)
    script.steps.update(start=StepOutcome("done", {}), route=StepOutcome("done", {}))
    script.status = {"state": "ready"}
    await reconciliation.reconcile_deployment(ctx, dep)
    assert dep.phase == DeploymentPhase.RUNNING.value

    monkeypatch.setattr(settings, "model_memory_bytes", 10 * 2**30)
    dep.generation += 1
    await reconciliation.reconcile_deployment(ctx, dep)

    assert dep.phase == DeploymentPhase.FAILED.value
    assert "also runs the Fadenstack server" in dep.phase_message


async def test_an_engine_that_died_fails_with_its_error(dbsession: AsyncSession, script: Script) -> None:
    env, _ = await _ready_environment(dbsession)
    dep = await _deployment(dbsession, env)
    script.steps["start"] = StepOutcome("done", {"pid": 1})
    script.status = {"state": "failed", "last_error": "Metal out of memory"}
    await reconciliation.reconcile_deployment(_Ctx(dbsession), dep)
    # The first death is retried after a back-off (see the crash-loop test below).
    assert dep.phase == DeploymentPhase.DEGRADED.value
    assert "Metal out of memory" in dep.phase_message


async def test_two_deployments_get_two_ports(dbsession: AsyncSession, script: Script) -> None:
    env, _ = await _ready_environment(dbsession)
    a = await _deployment(dbsession, env)
    b = await _deployment(dbsession, env)
    ctx = _Ctx(dbsession)
    await reconciliation.reconcile_deployment(ctx, a)
    await dbsession.flush()
    await reconciliation.reconcile_deployment(ctx, b)
    ports = {d.observed_status_json["native"]["public_port"] for d in (a, b)}
    assert len(ports) == 2


async def test_a_delete_unroutes_then_stops_then_sets_deleted_itself(dbsession: AsyncSession, script: Script) -> None:
    env, _ = await _ready_environment(dbsession)
    dep = await _deployment(dbsession, env)
    ctx = _Ctx(dbsession)
    script.steps.update(start=StepOutcome("done", {}), route=StepOutcome("done", {}))
    script.status = {"state": "ready"}
    await reconciliation.reconcile_deployment(ctx, dep)
    assert dep.phase == DeploymentPhase.RUNNING.value
    public = dep.observed_status_json["native"]["public_port"]

    dep.desired_state = DeploymentDesiredState.DELETED.value
    script.asked.clear()
    await reconciliation.reconcile_deployment(ctx, dep)
    assert dep.phase == DeploymentPhase.STOPPING.value
    assert script.asked[0][0] == "unroute"
    assert script.asked[0][2]["action"] == "remove" and script.asked[0][2]["public_port"] == public

    script.steps["unroute"] = StepOutcome("done", {})
    await reconciliation.reconcile_deployment(ctx, dep)
    assert [s for s, _, _ in script.asked] == ["unroute", "unroute", "stop"]
    assert dep.phase == DeploymentPhase.STOPPING.value

    script.steps["stop"] = StepOutcome("done", {"stopped": True})
    dep_id = dep.id
    result = await reconciliation.reconcile_deployment(ctx, dep)
    assert result["reason"] == "deleted", "the manager sets DELETED and the reconciler purges the row"
    await dbsession.flush()
    assert await dbsession.get(InferenceDeployment, dep_id) is None


async def test_a_deployment_on_a_mac_that_lost_its_capability_fails_instead_of_waiting(
    dbsession: AsyncSession, script: Script,
) -> None:
    env, mac = await _ready_environment(dbsession)
    dep = await _deployment(dbsession, env)
    mac.capabilities_json = {k: v for k, v in MAC.items() if k != "native_runtime"}
    await dbsession.flush()
    await reconciliation.reconcile_deployment(_Ctx(dbsession), dep)
    assert dep.phase == DeploymentPhase.FAILED.value
    assert "Update the agent" in dep.phase_message
    assert dep.observed_generation == dep.generation


# ── the four places that said "ray", with a Ray environment ──────────────


async def test_reconcile_runs_the_ray_only_steps_for_ray_and_only_for_ray(
    dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch, script: Script,
) -> None:
    from faden_backend.services.inference.drivers.ray import post_reconcile
    from faden_backend.services.inference.drivers.ray.environment import RayEnvironmentManager

    calls: list[tuple[str, Any]] = []

    async def member_status(session: Any, env: Any) -> None:
        calls.append(("member", env.id))

    async def prometheus(session: Any, env: Any, driver: Any = None) -> None:
        calls.append(("prometheus", getattr(driver, "key", None)))

    async def ray_pass(self: Any, session: Any, environment: Any, **_: Any) -> None:
        return None

    monkeypatch.setattr(RayEnvironmentManager, "reconcile_environment", ray_pass)
    monkeypatch.setattr(post_reconcile, "sync_member_status", member_status)
    monkeypatch.setattr(post_reconcile, "sync_prometheus_targets", prometheus)

    ray_env = await _environment(dbsession, driver="ray")
    await reconciliation.reconcile_environment(_Ctx(dbsession), ray_env)
    assert calls == [("member", ray_env.id), ("prometheus", "ray")]

    calls.clear()
    mac_env = await _environment(dbsession)
    await _member(dbsession, mac_env, await _node(dbsession, MAC))
    await reconciliation.reconcile_environment(_Ctx(dbsession), mac_env)
    assert calls == []


async def test_the_hardware_view_resolves_each_cluster_under_its_own_driver(dbsession: AsyncSession) -> None:
    from faden_backend.services.marketplace.hardware import cluster_hardware

    ray_env = await _environment(dbsession, driver="ray")
    await _member(dbsession, ray_env, await _node(dbsession, GB10, host="10.0.1.1"))
    mac_env = await _environment(dbsession)
    await _member(dbsession, mac_env, await _node(dbsession, MAC, host="10.0.1.2"))

    by_name = {c.name: c for c in await cluster_hardware(dbsession)}
    ray_bundle = default_bundle_registry.resolve_for_node(
        (await dbsession.execute(select(InfraNode).where(InfraNode.host == "10.0.1.1"))).scalar_one(), driver="ray",
    )
    assert by_name[ray_env.name].vllm_version == ray_bundle.compatibility_matrix.vllm_version
    assert by_name[mac_env.name].vllm_version == "0.34.0"


async def test_the_planner_asks_for_the_environments_driver(dbsession: AsyncSession) -> None:
    from faden_backend.services.inference.planner import MultiNodeFabricPlanner as InferenceEnvironmentPlanner

    gb10 = await _node(dbsession, GB10, host="10.0.2.1")
    mac = await _node(dbsession, MAC, host="10.0.2.2")
    ray = InferenceEnvironmentPlanner._runtime_readiness(None, [gb10])  # noqa: SLF001 - default is Ray, as before
    assert ray.compatible
    assert InferenceEnvironmentPlanner._runtime_readiness(None, [gb10], driver="ray") == ray  # noqa: SLF001
    native = InferenceEnvironmentPlanner._runtime_readiness(None, [mac], driver="vllm-metal")  # noqa: SLF001
    assert native.compatible
    refused = InferenceEnvironmentPlanner._runtime_readiness(None, [mac], driver="ray")  # noqa: SLF001
    assert not refused.compatible
    assert "No certified Ray runtime bundle" in refused.detail or any(
        "No certified Ray runtime bundle" in v for v in refused.node_results.values()
    )


async def test_the_runtime_list_asks_each_bundle_under_its_driver(
    client: AsyncClient, authed_fapp: FastAPI, dbsession: AsyncSession,  # noqa: F811
) -> None:
    mac = await _node(dbsession, MAC, host="10.0.3.1")
    x86 = await _node(dbsession, X86, host="10.0.3.2")
    r = await client.get(f"{API}/runtime-bundles", params={"node_id": [str(mac.id), str(x86.id)]})
    assert r.status_code == 200, r.text
    rows = {b["bundle_id"]: b for b in r.json()}
    native = rows["faden-native-vllm-metal-darwin-arm64-vllm0.34.0"]
    assert native["image"] == "ghcr.io/fadenstack/mac-runtime-arm64:vllm0.34.0-metal0.34.0-1"
    assert str(mac.id) in native["compatible_node_ids"]
    assert str(x86.id) in native["incompatible"]
    x86_default = default_bundle_registry.resolve_for_node(x86, driver="ray")
    assert str(x86.id) in rows[x86_default.bundle_id]["compatible_node_ids"]
    assert str(mac.id) in rows[x86_default.bundle_id]["incompatible"]


async def test_a_machine_may_fetch_the_native_carrier(dbsession: AsyncSession) -> None:
    from faden_backend.web.api.node_files.views import _images_a_node_may_fetch

    allowed = await _images_a_node_may_fetch(dbsession)
    assert "ghcr.io/fadenstack/mac-runtime-arm64:vllm0.34.0-metal0.34.0-1" in allowed
    for bundle in default_bundle_registry.bundles_for_driver("ray"):
        assert bundle.container.image in allowed or f"{bundle.container.image}:latest" in allowed


async def test_stopping_the_environment_takes_the_engine_down_and_waits(dbsession: AsyncSession, script: Script) -> None:
    env, _ = await _ready_environment(dbsession)
    dep = await _deployment(dbsession, env)
    ctx = _Ctx(dbsession)
    script.steps.update(start=StepOutcome("done", {}), route=StepOutcome("done", {}))
    script.status = {"state": "ready"}
    await reconciliation.reconcile_deployment(ctx, dep)
    assert dep.phase == DeploymentPhase.RUNNING.value
    public = dep.observed_status_json["native"]["public_port"]

    env.desired_state = "stopped"
    script.steps.update(unroute=StepOutcome("done", {}), stop=StepOutcome("done", {}))
    script.asked.clear()
    await reconciliation.reconcile_deployment(ctx, dep)
    assert [s for s, _, _ in script.asked] == ["unroute", "stop"]
    assert dep.phase == DeploymentPhase.PENDING.value
    assert "starts again with it" in dep.phase_message
    assert dep.observed_status_json["native"]["public_port"] == public, "it comes back on the same port"


async def test_a_parked_deployment_sends_nothing_more_while_its_environment_is_stopped(
    dbsession: AsyncSession, script: Script,
) -> None:
    """Review #2: after unroute and stop succeeded, the next passes send no command."""
    env, _ = await _ready_environment(dbsession)
    dep = await _deployment(dbsession, env)
    ctx = _Ctx(dbsession)
    script.steps.update(start=StepOutcome("done", {}), route=StepOutcome("done", {}))
    script.status = {"state": "ready"}
    await reconciliation.reconcile_deployment(ctx, dep)
    env.desired_state = "stopped"
    script.steps.update(unroute=StepOutcome("done", {}), stop=StepOutcome("done", {}))
    await reconciliation.reconcile_deployment(ctx, dep)
    script.asked.clear()
    for _ in range(3):
        await reconciliation.reconcile_deployment(ctx, dep)
    assert script.asked == []
    assert dep.phase == DeploymentPhase.PENDING.value

    # The environment starts again: so does the model, on its old port.
    public = dep.observed_status_json["native"]["public_port"]
    env.desired_state = "running"
    script.steps.pop("start")
    await reconciliation.reconcile_deployment(ctx, dep)
    start = next(p for s, _, p in script.asked if s == "start")
    assert start["port"] == public + 20000


async def test_a_crashing_engine_backs_off_then_gives_up_until_asked_again(
    dbsession: AsyncSession, script: Script, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review #3: no restart loop. 30 s, 60 s, 120 s, then FAILED until an operator or a new generation."""
    from datetime import UTC, datetime, timedelta

    from faden_backend.services.inference.drivers.vllm_metal import deployment as module
    from faden_backend.services.inference.service import _queue_for_reconcile

    clock = [datetime(2026, 11, 28, 12, 0, tzinfo=UTC)]

    class _Clock(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:  # noqa: ARG003
            return clock[0]

    monkeypatch.setattr(module, "datetime", _Clock)
    env, _ = await _ready_environment(dbsession)
    dep = await _deployment(dbsession, env)
    ctx = _Ctx(dbsession)
    script.steps["start"] = StepOutcome("done", {"pid": 1})
    script.status = {"state": "failed", "last_error": "Metal out of memory"}

    def starts() -> int:
        return sum(1 for s, _, _ in script.asked if s == "start")

    await reconciliation.reconcile_deployment(ctx, dep)  # start 1, dies
    assert starts() == 1
    assert dep.phase == DeploymentPhase.DEGRADED.value
    assert "again in 30 s" in dep.phase_message and "attempt 2 of 4" in dep.phase_message

    await reconciliation.reconcile_deployment(ctx, dep)  # still backing off
    assert starts() == 1

    for wait in (30, 60, 120):
        clock[0] += timedelta(seconds=wait + 1)
        await reconciliation.reconcile_deployment(ctx, dep)
    assert starts() == 4
    assert dep.phase == DeploymentPhase.FAILED.value
    assert "stopped 4 times" in dep.phase_message and "Metal out of memory" in dep.phase_message
    assert dep.observed_generation == dep.generation, "parked: out of the reconciler's queue"

    # Giving up still takes down whatever the machine has (a late start), once.
    teardown = [(s, p) for s, _, p in script.asked if s.startswith("giveup_")]
    assert [s for s, _ in teardown] == ["giveup_unroute", "giveup_stop"]
    assert teardown[1][1]["deployment_id"] == str(dep.id)

    clock[0] += timedelta(hours=1)
    await reconciliation.reconcile_deployment(ctx, dep)
    assert starts() == 4, "given up: no start without an operator"
    assert sum(1 for s, _, _ in script.asked if s.startswith("giveup_")) == 2, "sent once"

    _queue_for_reconcile(dep)  # the operator's "reconcile"
    await reconciliation.reconcile_deployment(ctx, dep)
    assert starts() == 5

    script.status = {"state": "ready"}
    script.steps["route"] = StepOutcome("done", {})
    clock[0] += timedelta(seconds=31)
    await reconciliation.reconcile_deployment(ctx, dep)
    assert dep.phase == DeploymentPhase.RUNNING.value
    assert "restarts" not in dep.observed_status_json["native"]


async def test_a_new_generation_gets_a_fresh_set_of_restarts(dbsession: AsyncSession, script: Script) -> None:
    env, _ = await _ready_environment(dbsession)
    dep = await _deployment(dbsession, env)
    native = {"commands": {}, "restarts": {"generation": dep.generation, "count": 4, "gave_up": True, "last_error": "x"}}
    dep.observed_status_json = {"native": native}
    dep.observed_generation = dep.generation
    await reconciliation.reconcile_deployment(_Ctx(dbsession), dep)
    assert not any(s == "start" for s, _, _ in script.asked)
    dep.generation += 1
    await reconciliation.reconcile_deployment(_Ctx(dbsession), dep)
    assert any(s == "start" for s, _, _ in script.asked)


# ── a refusal that cannot change is not started again ────────────────────

_AGENT_SENTENCE = "model files bring code (config.json: auto_map): they would run their own code on this machine"


async def _passes(ctx: _Ctx, dep: InferenceDeployment, n: int) -> None:
    for _ in range(n):
        await reconciliation.reconcile_deployment(ctx, dep)


def _starts(script: Script) -> int:
    return sum(1 for s, _, _ in script.asked if s == "start")


async def test_a_start_refused_for_model_code_is_not_started_again(dbsession: AsyncSession, script: Script) -> None:
    env, _ = await _ready_environment(dbsession)
    dep = await _deployment(dbsession, env)
    script.steps["start"] = StepOutcome("failed", {}, _AGENT_SENTENCE, "model_code")
    await _passes(_Ctx(dbsession), dep, 5)
    assert _starts(script) == 1
    assert dep.phase == DeploymentPhase.FAILED.value
    assert dep.observed_status_json["native"]["restarts"]["gave_up"] is True
    assert _AGENT_SENTENCE in dep.phase_message
    assert "own code" in dep.phase_message and "Change the model or the deployment" in dep.phase_message
    assert [s for s, _, _ in script.asked if s.startswith("giveup_")] == ["giveup_unroute", "giveup_stop"]


async def test_a_start_that_fails_with_another_code_is_still_restarted(dbsession: AsyncSession, script: Script) -> None:
    env, _ = await _ready_environment(dbsession)
    dep = await _deployment(dbsession, env)
    script.steps["start"] = StepOutcome("failed", {}, "disk full", "internal_error")
    await _passes(_Ctx(dbsession), dep, 2)
    assert dep.phase == DeploymentPhase.DEGRADED.value
    assert "Starting it again in 30 s" in dep.phase_message
    assert not dep.observed_status_json["native"]["restarts"].get("gave_up")


async def test_an_engine_that_refused_repository_code_is_not_restarted(dbsession: AsyncSession, script: Script) -> None:
    env, _ = await _ready_environment(dbsession)
    dep = await _deployment(dbsession, env)
    script.steps["start"] = StepOutcome("done", {"pid": 1})
    sentence = "Running a model repository's own code is not offered here."
    script.status = {"state": "failed", "last_error": sentence, "refused": "repository_code"}
    await _passes(_Ctx(dbsession), dep, 5)
    assert _starts(script) == 1
    assert dep.phase == DeploymentPhase.FAILED.value
    assert sentence in dep.phase_message and "own code" in dep.phase_message
    assert "Starting it again" not in dep.phase_message


_LISTENER_SENTENCE = (
    "stopped by the agent: the engine listened on 0.0.0.0:50123 (tcp), an address other than 127.0.0.1"
)


async def test_an_engine_the_agent_stopped_for_its_listener_is_not_restarted(dbsession: AsyncSession, script: Script) -> None:
    env, _ = await _ready_environment(dbsession)
    dep = await _deployment(dbsession, env)
    script.steps["start"] = StepOutcome("done", {"pid": 1})
    script.status = {"state": "failed", "last_error": _LISTENER_SENTENCE, "refused": "network_listener"}
    await _passes(_Ctx(dbsession), dep, 5)
    assert _starts(script) == 1
    assert dep.phase == DeploymentPhase.FAILED.value
    restarts = dep.observed_status_json["native"]["restarts"]
    assert restarts["gave_up"] is True and restarts["listener"] is True and restarts["count"] == 1
    assert dep.phase_message.startswith("Stopped by the agent: the engine listened on 0.0.0.0:50123 (tcp)")
    assert "Not starting it again" in dep.phase_message and "Check the model and the runtime" in dep.phase_message
    assert "Starting it again" not in dep.phase_message and "own code" not in dep.phase_message
    assert [s for s, _, _ in script.asked if s.startswith("giveup_")] == ["giveup_unroute", "giveup_stop"]


_OUTSIDE_SENTENCE = (
    "stopped by the agent: another process of this account, process 700 (faden-agent, "
    "/Library/Fadenstack/agent/0.9.0-0123456789ab/faden-agent) had a connection on 192.0.2.5:51000 (tcp), "
    "an address other than 127.0.0.1; kill: sent"
)
_ENDS = "End that process before you start the deployment again."


@pytest.mark.parametrize("field", [True, False], ids=["with the field", "an older agent: the text"])
async def test_a_stop_for_another_process_says_to_end_it(dbsession: AsyncSession, script: Script, field: bool) -> None:
    env, _ = await _ready_environment(dbsession)
    dep = await _deployment(dbsession, env)
    script.steps["start"] = StepOutcome("done", {"pid": 1})
    script.status = {"state": "failed", "last_error": _OUTSIDE_SENTENCE, "refused": "network_listener"}
    if field:
        script.status["outside_process"] = {"pid": 700, "name": "faden-agent", "kill": "sent"}
    await _passes(_Ctx(dbsession), dep, 5)
    assert dep.phase == DeploymentPhase.FAILED.value
    message = dep.phase_message
    assert "process 700" in message and "faden-agent" in message
    assert message.endswith(_ENDS) and "Check the model and the runtime" not in message


async def test_the_engines_own_listener_still_says_to_check_the_model(dbsession: AsyncSession, script: Script) -> None:
    env, _ = await _ready_environment(dbsession)
    dep = await _deployment(dbsession, env)
    script.steps["start"] = StepOutcome("done", {"pid": 1})
    script.status = {"state": "failed", "last_error": _LISTENER_SENTENCE, "refused": "network_listener"}
    await _passes(_Ctx(dbsession), dep, 5)
    assert dep.phase_message.endswith("Check the model and the runtime before you start the deployment again.")
    assert _ENDS not in dep.phase_message


async def test_an_engine_the_agent_stopped_for_its_listener_is_given_up_after_it_served(
    dbsession: AsyncSession, script: Script
) -> None:
    """The first pass sees it ready, the next sees it stopped by the agent."""
    env, _ = await _ready_environment(dbsession)
    dep = await _deployment(dbsession, env)
    ctx = _Ctx(dbsession)
    script.steps["start"] = StepOutcome("done", {"pid": 1})
    script.status = {"state": "starting"}
    await _passes(ctx, dep, 1)
    assert dep.phase != DeploymentPhase.FAILED.value
    script.status = {"state": "failed", "last_error": _LISTENER_SENTENCE, "refused": "network_listener"}
    await _passes(ctx, dep, 1)
    assert dep.phase == DeploymentPhase.FAILED.value
    starts = _starts(script)
    await _passes(ctx, dep, 4)  # given up: no start from here on
    assert _starts(script) == starts and dep.phase == DeploymentPhase.FAILED.value


async def test_after_a_listener_stop_a_new_generation_starts_once_more(dbsession: AsyncSession, script: Script) -> None:
    env, _ = await _ready_environment(dbsession)
    dep = await _deployment(dbsession, env)
    ctx = _Ctx(dbsession)
    script.steps["start"] = StepOutcome("done", {"pid": 1})
    script.status = {"state": "failed", "last_error": _LISTENER_SENTENCE, "refused": "network_listener"}
    await _passes(ctx, dep, 3)
    assert _starts(script) == 1 and dep.phase == DeploymentPhase.FAILED.value
    dep.generation += 1
    await _passes(ctx, dep, 1)
    assert _starts(script) == 2


async def test_a_start_the_agent_refused_for_an_outside_listener_is_not_tried_again(
    dbsession: AsyncSession, script: Script
) -> None:
    env, _ = await _ready_environment(dbsession)
    dep = await _deployment(dbsession, env)
    sentence = (
        "no engine is started: process 4242 (nc, /usr/bin/nc) listened on 0.0.0.0:5000 (tcp), an address other "
        "than 127.0.0.1. End that process before starting the deployment again."
    )
    script.steps["start"] = StepOutcome("failed", {}, sentence, "network_listener")
    await _passes(_Ctx(dbsession), dep, 5)
    assert _starts(script) == 1 and dep.phase == DeploymentPhase.FAILED.value
    assert dep.phase_message.startswith("No engine is started: process 4242 (nc, /usr/bin/nc)")
    assert dep.phase_message.count("End that process") == 1 and "Not starting it again" in dep.phase_message
    assert ".." not in dep.phase_message and "Starting it again in" not in dep.phase_message


async def test_an_engine_that_failed_without_the_flag_is_still_restarted(dbsession: AsyncSession, script: Script) -> None:
    env, _ = await _ready_environment(dbsession)
    dep = await _deployment(dbsession, env)
    script.steps["start"] = StepOutcome("done", {"pid": 1})
    script.status = {"state": "failed", "last_error": "Metal out of memory"}
    await _passes(_Ctx(dbsession), dep, 2)
    assert dep.phase == DeploymentPhase.DEGRADED.value
    assert "Starting it again in 30 s" in dep.phase_message


async def test_after_a_refusal_a_new_generation_starts_once_more(dbsession: AsyncSession, script: Script) -> None:
    env, _ = await _ready_environment(dbsession)
    dep = await _deployment(dbsession, env)
    ctx = _Ctx(dbsession)
    script.steps["start"] = StepOutcome("failed", {}, _AGENT_SENTENCE, "model_code")
    await _passes(ctx, dep, 3)
    assert _starts(script) == 1 and dep.phase == DeploymentPhase.FAILED.value
    dep.generation += 1
    await _passes(ctx, dep, 1)
    assert _starts(script) == 2


async def test_a_failed_command_carries_the_agents_error_code(dbsession: AsyncSession) -> None:
    from types import SimpleNamespace

    node = uuid.uuid4()
    cmd = SimpleNamespace(
        id=uuid.uuid4(), node_id=node, status="failed", result_json={}, error_message="nope", error_code="model_code",
    )

    class _Gateway:
        async def issue(self, **_: Any) -> Any:
            return cmd

        async def wait(self, *_: Any, **__: Any) -> Any:
            return cmd

    commands = NativeCommands.__new__(NativeCommands)
    commands._gateway, commands._record, commands._owner = _Gateway(), {}, "t"  # noqa: SLF001
    out = await commands.step("start", node_id=node, command_type="start_native_worker", payload={}, timeout_sec=5)
    assert out.failed and out.error == "nope" and out.error_code == "model_code"


# ── Ray still gets every Ray step (review #6, #9) ────────────────────────


async def test_a_ray_reconcile_still_syncs_members_and_metrics_with_its_own_driver(
    dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    from faden_backend.services.inference.drivers.ray.environment import RayEnvironmentManager
    from faden_backend.services.llm import monitoring

    async def ray_pass(self: Any, session: Any, environment: Any, **_: Any) -> None:
        return None

    ray_cls = registry.get("ray")

    scraped: list[str] = []

    async def scrape(self: Any, session: Any, metrics: Any, environment: Any) -> list[Any]:
        scraped.append(self.key)
        return [SimpleNamespace(address="10.0.9.1", port=8080)]

    class _Provisioner:
        synced: list[Any] = []

        async def sync_ray_targets(self, **kw: Any) -> int:
            self.synced.append(kw["targets"])
            return 1

        async def provision_environment(self, **_: Any) -> None:
            return None

        async def remove_ray_targets(self, *_: Any, **__: Any) -> int:
            return 0

    provisioner = _Provisioner()
    monkeypatch.setattr(RayEnvironmentManager, "reconcile_environment", ray_pass)
    monkeypatch.setattr(ray_cls, "_scrape_targets", scrape)
    monkeypatch.setattr(monitoring, "get_monitoring_provisioner", lambda: provisioner)

    env = await _environment(dbsession, driver="ray")
    node = await _node(dbsession, GB10, host="10.0.9.1")
    await _member(dbsession, env, node)
    env.status = EnvironmentStatus.READY
    env.observed_status_json = {
        "cluster": {
            "alive": True,
            "nodes": [{"alive": True, "node_ip": "10.0.9.1", "node_name": "10.0.9.1", "node_manager_address": "10.0.9.1"}],
            "metrics": {"targets": [{"address": "10.0.9.1", "port": 8080}]},
        },
    }
    await dbsession.flush()

    await reconciliation.reconcile_environment(_Ctx(dbsession), env)

    member = (await dbsession.execute(select(InferenceEnvironmentNode).where(InferenceEnvironmentNode.environment_id == env.id))).scalar_one()
    assert member.member_status == "alive", "member status synced from Ray's node records"
    assert scraped == ["ray"], "metrics resolved through the environment's own Ray driver"
    assert provisioner.synced == [[{"address": "10.0.9.1", "port": 8080}]]


async def test_add_node_still_runs_the_ray_tls_check_for_ray(
    dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from faden_backend.services.inference import ray_tls

    async def refuse(session: Any, environment: Any, node: Any) -> str:
        return "This machine cannot apply Ray TLS."

    monkeypatch.setattr(ray_tls, "member_refusal", refuse)
    env = await _environment(dbsession, driver="ray")
    env.config_json = {"ray_tls": True}
    await dbsession.flush()
    with pytest.raises(ConflictError, match="cannot apply Ray TLS"):
        await EnvironmentService(dbsession).add_node(env.id, (await _node(dbsession, GB10)).id)


@pytest.mark.parametrize("driver", ["vllm", "exo", "Ray"])
async def test_any_other_driver_string_gets_the_ray_tls_check_as_on_0_7_2(
    dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch, driver: str,
) -> None:
    """0.7.2 accepted any driver string and ran the TLS check for all of them; nothing is refused for its key."""
    from faden_backend.services.inference import ray_tls

    checked: list[Any] = []

    async def refusal(session: Any, environment: Any, node: Any) -> None:
        checked.append(node.id)
        return None

    monkeypatch.setattr(ray_tls, "member_refusal", refusal)
    env = await _environment(dbsession, driver=driver)
    env.config_json = {"ray_tls": True}
    await dbsession.flush()
    node = await _node(dbsession, GB10)
    await EnvironmentService(dbsession).add_node(env.id, node.id)
    assert checked == [node.id]


async def test_an_offline_mac_degrades_its_environment_and_its_serving_models(
    dbsession: AsyncSession, script: Script,
) -> None:
    """Review #7: an offline Mac is not READY."""
    env, mac = await _ready_environment(dbsession)
    dep = await _deployment(dbsession, env)
    ctx = _Ctx(dbsession)
    script.steps.update(stage=StepOutcome("done", {}), start=StepOutcome("done", {}), route=StepOutcome("done", {}))
    script.status = {"state": "ready"}
    await reconciliation.reconcile_deployment(ctx, dep)
    assert dep.phase == DeploymentPhase.RUNNING.value

    mac.status = "offline"
    await dbsession.flush()
    await reconciliation.reconcile_environment(ctx, env)
    assert env.status == EnvironmentStatus.DEGRADED
    assert "offline" in env.status_message
    script.asked.clear()
    await reconciliation.reconcile_deployment(ctx, dep)
    assert dep.phase == DeploymentPhase.DEGRADED.value
    assert script.asked == []



async def test_a_failed_workers_log_tail_is_returned_and_a_failed_answer_is_explained(
    dbsession: AsyncSession, script: Script,
) -> None:
    env, _mac = await _ready_environment(dbsession)
    dep = await _deployment(dbsession, env)
    driver = registry.get("vllm-metal")()
    script.status = {"ok": True, "lines": ["faden: starting", "zmq.error.ZMQError: ipc path too long"], "cursor": "9"}
    page = await driver.logs(dbsession, dep, source="engine", node_control=object())
    assert [line.message for line in page.lines][-1].startswith("zmq.error.ZMQError")
    assert page.next_cursor == "9"
    assert script.asked[-1][1] == "native_worker_logs"

    script.status = {"ok": False, "error": "no such deployment"}
    page = await driver.logs(dbsession, dep, source="engine", node_control=object())
    assert page.lines == [] and "no such deployment" in page.detail


# ── a delete on a Mac that is gone for good (round-2 review) ─────────────


async def test_a_delete_on_an_offline_mac_can_be_forced_and_is_cleaned_up_on_reconnect(
    dbsession: AsyncSession, script: Script,
) -> None:
    env, mac = await _ready_environment(dbsession)
    dep = await _deployment(dbsession, env)
    ctx = _Ctx(dbsession)
    script.steps.update(stage=StepOutcome("done", {}), start=StepOutcome("done", {}), route=StepOutcome("done", {}))
    script.status = {"state": "ready"}
    await reconciliation.reconcile_deployment(ctx, dep)
    public = dep.observed_status_json["native"]["public_port"]
    service = DeploymentService(dbsession)

    with pytest.raises(ConflictError, match="Delete it first"):
        await service.delete(dep.id, force=True)
    await service.delete(dep.id)
    await reconciliation.reconcile_deployment(ctx, dep)  # unroute sent; the machine does not answer
    assert dep.phase == DeploymentPhase.STOPPING.value
    with pytest.raises(ConflictError, match="still waiting for its machine"):
        await service.delete(dep.id, force=True)

    mac.status = "offline"
    await dbsession.flush()
    await service.delete(dep.id, force=True)
    dep_id = dep.id
    result = await reconciliation.reconcile_deployment(ctx, dep)
    assert result["reason"] == "deleted"
    await dbsession.flush()
    assert await dbsession.get(InferenceDeployment, dep_id) is None

    cleanup = env.observed_status_json["native"]["cleanup"]
    assert cleanup[str(dep_id)]["public_port"] == public
    script.asked.clear()
    await reconciliation.reconcile_environment(ctx, env)
    assert env.status == EnvironmentStatus.DEGRADED
    assert "Cleanup pending" in env.status_message
    assert script.asked == [("stage", NodeCommandType.STAGE_NATIVE_RUNTIME.value, script.asked[0][2])], "nothing for the cleanup while offline"

    mac.status = "healthy"
    await dbsession.flush()
    script.steps.update(unroute=StepOutcome("done", {}), stop=StepOutcome("done", {}))
    script.asked.clear()
    await reconciliation.reconcile_environment(ctx, env)
    kinds = [(s, p) for s, _, p in script.asked if s in ("unroute", "stop")]
    assert [s for s, _ in kinds] == ["unroute", "stop"]
    assert kinds[0][1]["action"] == "remove" and kinds[0][1]["public_port"] == public
    assert kinds[1][1]["deployment_id"] == str(dep_id)
    assert env.observed_status_json["native"]["cleanup"] == {}
    assert env.status == EnvironmentStatus.READY and env.status_message is None


async def test_force_delete_is_for_standalone_only(dbsession: AsyncSession) -> None:
    env = await _environment(dbsession, driver="ray")
    dep = await _deployment(dbsession, env)
    with pytest.raises(
        ConflictError, match=r"Only a deployment on a Mac \(vLLM Metal\) environment can be force-deleted\.",
    ):
        await DeploymentService(dbsession).delete(dep.id, force=True)



async def test_the_stage_payload_carries_the_unpacked_size_when_the_manifest_has_one(
    dbsession: AsyncSession, script: Script, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.test_native_bundles import darwin_target, native_manifest

    from faden_backend.services.inference.bundles import native_bundle_from_manifest

    manifest = native_manifest()
    manifest["native"]["unpacked_size_bytes"] = 2_158_704_640
    bundle = native_bundle_from_manifest(
        manifest, bundle_id="faden-native-vllm-metal-darwin-arm64-vllm0.34.0", display_name="Mac runtime",
        driver="standalone", target_architecture=darwin_target(),
    )
    monkeypatch.setitem(default_bundle_registry._bundles, bundle.bundle_id, bundle)  # noqa: SLF001
    env = await _environment(dbsession)
    await _member(dbsession, env, await _node(dbsession, MAC))
    await reconciliation.reconcile_environment(_Ctx(dbsession), env)
    payload = next(p for s, _, p in script.asked if s == "stage")
    assert payload["unpacked_size_bytes"] == 2_158_704_640


SCRAPE = 'INFO:     127.0.0.1:50290 - "GET /metrics HTTP/1.1" 200 OK'


async def test_the_engine_log_drops_scrape_and_probe_lines_and_keeps_the_rest(
    dbsession: AsyncSession, script: Script,
) -> None:
    env, _mac = await _ready_environment(dbsession)
    dep = await _deployment(dbsession, env)
    driver = registry.get("vllm-metal")()
    real = ["faden: starting", "WARNING: slow step", 'INFO:     127.0.0.1:1 - "POST /v1/chat HTTP/1.1" 200 OK',
            'INFO:     127.0.0.1:2 - "GET /metrics HTTP/1.1" 500 Internal Server Error']
    health = 'INFO:     127.0.0.1:3 - "GET /health HTTP/1.1" 200 OK'
    script.status = {"ok": True, "lines": [*real[:2], *([SCRAPE, health] * 20), *real[2:]], "cursor": "42"}
    page = await driver.logs(dbsession, dep, source="engine", tail=3, node_control=object())
    assert [line.message for line in page.lines] == real[1:]  # last 3 real lines, in order
    assert script.asked[-1][2]["tail"] == 12  # asked for more than tail, to have enough left after filtering

    await driver.logs(dbsession, dep, source="engine", tail=1000, node_control=object())
    assert script.asked[-1][2]["tail"] == 2000  # never above what the agent allows


async def test_a_page_of_only_scrape_lines_is_empty_and_the_cursor_still_advances(
    dbsession: AsyncSession, script: Script,
) -> None:
    env, _mac = await _ready_environment(dbsession)
    dep = await _deployment(dbsession, env)
    driver = registry.get("vllm-metal")()
    script.status = {"ok": True, "lines": [SCRAPE] * 5, "cursor": "777"}
    page = await driver.logs(dbsession, dep, source="engine", tail=5, cursor="700", node_control=object())
    assert page.lines == [] and page.detail in (None, "")
    assert page.next_cursor == "777"
    assert script.asked[-1][2]["cursor"] == "700"


# ── a deployment that gave up is no longer published ─────────────────────


def _fake_gateway_sync() -> Any:
    from unittest.mock import AsyncMock, MagicMock

    sync = MagicMock()
    sync.enabled = True
    for name in ("publish_inference_endpoint", "deactivate_source", "reactivate_source", "retire_source", "set_source_health"):
        setattr(sync, name, AsyncMock())
    return sync


async def _endpoint(session: AsyncSession, dep: InferenceDeployment) -> InferenceEndpoint:
    await session.flush()
    rows = await session.execute(select(InferenceEndpoint).where(InferenceEndpoint.deployment_id == dep.id))
    endpoint = rows.scalar_one()
    await session.refresh(endpoint)
    return endpoint


async def _running(ctx: _Ctx, dep: InferenceDeployment, script: Script) -> None:
    script.steps.update(start=StepOutcome("done", {"pid": 1}), route=StepOutcome("done", {}))
    script.status = {"state": "ready"}
    await _passes(ctx, dep, 1)
    assert dep.phase == DeploymentPhase.RUNNING.value and dep.ready_replicas == 1
    assert (await _endpoint(ctx.session, dep)).status == EndpointStatus.PUBLISHED.value


async def _assert_not_routable(session: AsyncSession, dep: InferenceDeployment) -> None:
    from faden_backend.services.inference.publication import InferencePublicationCoordinator

    sync = _fake_gateway_sync()
    await InferencePublicationCoordinator(session, gateway_sync=sync).reconcile_deployment_publication(dep)
    sync.publish_inference_endpoint.assert_not_awaited()
    sync.set_source_health.assert_awaited_once()
    assert sync.set_source_health.await_args.kwargs["enabled"] is False


async def _assert_given_up(ctx: _Ctx, dep: InferenceDeployment, script: Script) -> None:
    assert dep.phase == DeploymentPhase.FAILED.value
    assert dep.ready_replicas == 0
    endpoint = await _endpoint(ctx.session, dep)
    assert endpoint.status == EndpointStatus.RETIRED.value
    assert "gave up" in endpoint.status_message and "converged" not in endpoint.status_message
    assert [s for s, _, _ in script.asked if s.startswith("giveup_")] == ["giveup_unroute", "giveup_stop"]
    await _assert_not_routable(ctx.session, dep)


async def test_a_running_deployment_that_gives_up_is_retired_and_not_routable(dbsession: AsyncSession, script: Script) -> None:
    env, _ = await _ready_environment(dbsession)
    dep = await _deployment(dbsession, env)
    ctx = _Ctx(dbsession)
    await _running(ctx, dep, script)
    script.status = {"state": "failed", "last_error": _LISTENER_SENTENCE, "refused": "network_listener"}
    await _passes(ctx, dep, 1)
    await _assert_given_up(ctx, dep, script)
    # The next passes keep it so.
    await _passes(ctx, dep, 3)
    assert dep.phase == DeploymentPhase.FAILED.value and dep.ready_replicas == 0
    assert (await _endpoint(dbsession, dep)).status == EndpointStatus.RETIRED.value
    await _assert_not_routable(dbsession, dep)


async def test_a_running_deployment_that_failed_its_last_restart_is_not_routable(dbsession: AsyncSession, script: Script) -> None:
    from faden_backend.services.inference.drivers.vllm_metal import deployment as driver

    env, _ = await _ready_environment(dbsession)
    dep = await _deployment(dbsession, env)
    ctx = _Ctx(dbsession)
    await _running(ctx, dep, script)
    script.status = {"state": "failed", "last_error": "Metal out of memory"}
    for _ in range(driver.MAX_RESTARTS + 1):
        native = dep.observed_status_json["native"]
        if native.get("restarts"):
            native["restarts"].pop("next_at", None)  # the back-off has passed
            dep.observed_status_json = dict(dep.observed_status_json)
        await _passes(ctx, dep, 1)
    assert dep.observed_status_json["native"]["restarts"]["gave_up"] is True
    await _assert_given_up(ctx, dep, script)


@pytest.mark.parametrize("how", ["status_repository_code", "start_model_code"])
async def test_a_running_deployment_whose_model_files_are_refused_is_not_routable(
    dbsession: AsyncSession, script: Script, how: str,
) -> None:
    env, _ = await _ready_environment(dbsession)
    dep = await _deployment(dbsession, env)
    ctx = _Ctx(dbsession)
    await _running(ctx, dep, script)
    if how == "status_repository_code":
        script.status = {"state": "failed", "last_error": _AGENT_SENTENCE, "refused": "repository_code"}
    else:
        dep.generation += 1  # a new generation starts again, and its start is refused
        script.steps["start"] = StepOutcome("failed", {}, _AGENT_SENTENCE, "model_code")
    await _passes(ctx, dep, 1)
    await _assert_given_up(ctx, dep, script)


async def test_other_ways_to_fail_a_published_deployment_retire_it_too(dbsession: AsyncSession, script: Script) -> None:
    env, _ = await _ready_environment(dbsession)
    dep = await _deployment(dbsession, env)
    ctx = _Ctx(dbsession)
    await _running(ctx, dep, script)
    script.steps["route"] = StepOutcome("failed", {}, "port busy")
    dep.generation += 1
    await _passes(ctx, dep, 1)
    assert dep.phase == DeploymentPhase.FAILED.value and "did not take port" in dep.phase_message
    assert dep.ready_replicas == 0
    assert (await _endpoint(dbsession, dep)).status == EndpointStatus.RETIRED.value
    await _assert_not_routable(dbsession, dep)


async def test_an_operator_retry_after_giving_up_publishes_again(dbsession: AsyncSession, script: Script) -> None:
    env, _ = await _ready_environment(dbsession)
    dep = await _deployment(dbsession, env)
    ctx = _Ctx(dbsession)
    await _running(ctx, dep, script)
    script.status = {"state": "failed", "last_error": _LISTENER_SENTENCE, "refused": "network_listener"}
    await _passes(ctx, dep, 1)
    await _assert_given_up(ctx, dep, script)

    dep.observed_generation = (dep.generation or 0) - 1  # request_reconcile
    script.status = {"state": "ready"}
    await _passes(ctx, dep, 1)
    assert dep.phase == DeploymentPhase.RUNNING.value and dep.ready_replicas == 1
    assert (await _endpoint(dbsession, dep)).status == EndpointStatus.PUBLISHED.value


# ── the packet-filter stop is final until the deployment is started again ─

_PF_REASON = "no pf anchor loaded for _fadenagent"


async def test_a_start_the_agent_refused_for_the_packet_filter_is_not_tried_again(dbsession: AsyncSession, script: Script) -> None:
    env, mac = await _ready_environment(dbsession)
    dep = await _deployment(dbsession, env)
    sentence = (
        f"the packet-filter rule for the service account is not active ({_PF_REASON}); see `faden-agent status`"
    )
    script.steps["start"] = StepOutcome("failed", {}, sentence, "packet_filter")
    await _passes(_Ctx(dbsession), dep, 5)
    assert _starts(script) == 1
    assert dep.phase == DeploymentPhase.FAILED.value and dep.ready_replicas == 0
    assert mac.agent_id in dep.phase_message and _PF_REASON in dep.phase_message
    assert dep.phase_message.startswith("The packet-filter rule for the Fadenstack service account on ")
    assert "The deployment stays stopped" in dep.phase_message and "faden-agent status" in dep.phase_message
    assert "Starting it again in" not in dep.phase_message
    assert [s for s, _, _ in script.asked if s.startswith("giveup_")] == ["giveup_unroute", "giveup_stop"]


def test_the_packet_filter_message_reads_as_written_for_the_help() -> None:
    node = SimpleNamespace(agent_id="mac-01")
    said = {"packet_filter": True, "last_error": "did not start: pf is not enabled"}
    assert VllmMetalDeploymentManager._gave_up_message(said, node) == (
        "The packet-filter rule for the Fadenstack service account on mac-01 is not active: pf is not enabled. "
        "The deployment stays stopped. Run `sudo faden-agent status` on that Mac. "
        'When it shows "Packet filter: active", start the deployment again.'
    )
    said["last_error"] = "pf is not enabled. "
    again = VllmMetalDeploymentManager._gave_up_message(said, node)
    assert "active: pf is not enabled. The deployment" in again


async def test_a_running_deployment_the_agent_stopped_for_the_packet_filter_gives_up_at_once(
    dbsession: AsyncSession, script: Script,
) -> None:
    env, mac = await _ready_environment(dbsession)
    dep = await _deployment(dbsession, env)
    ctx = _Ctx(dbsession)
    await _running(ctx, dep, script)
    script.status = {
        "state": "failed", "refused": "packet_filter",
        "last_error": f"stopped by the agent: the packet-filter rule for the service account is not active ({_PF_REASON})",
    }
    await _passes(ctx, dep, 1)
    await _assert_given_up(ctx, dep, script)
    starts = _starts(script)
    restarts = dep.observed_status_json["native"]["restarts"]
    assert restarts["gave_up"] is True and restarts["packet_filter"] is True and restarts["count"] == 1
    assert mac.agent_id in dep.phase_message and _PF_REASON in dep.phase_message
    assert "stopped by the agent" not in dep.phase_message
    await _passes(ctx, dep, 3)
    assert _starts(script) == starts and dep.phase == DeploymentPhase.FAILED.value and dep.ready_replicas == 0
