"""G1 characterization (golden) tests for the Ray driver and shared inference/marketplace seams.

Every expected JSON file in ``ray/`` was recorded from the unchanged base commit.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from faden_backend.db.dao.inference_dao import EnvironmentDAO
from faden_backend.db.dao.node_control_dao import NodeControlDAO
from faden_backend.db.dao.rbac_dao import RbacDAO
from faden_backend.db.models.inference import (
    DeploymentDesiredState,
    EnvironmentStatus,
    InferenceControlPlane,
    InferenceDeployment,
    InferenceEnvironment,
    InferenceEnvironmentNode,
)
from faden_backend.db.models.llm import LLMModel, ModelSource, ModelStatus
from faden_backend.db.models.node_control import InfraNode, NodeCommandType
from faden_backend.db.models.users import User, current_active_user
from faden_backend.services.inference import bundles, reconciliation, takeover
from faden_backend.services.inference.drivers.ray import deployment as ray_deployment
from faden_backend.services.inference.drivers.ray.compiler import compile_deployment
from faden_backend.services.inference.drivers.ray.driver import RayDriver
from faden_backend.services.inference.reconciliation import ReconciliationContext
from faden_backend.services.inference.service import (
    ControlPlaneService,
    DeploymentService,
    EnvironmentService,
)
from faden_backend.services.marketplace import facts, hub, recipes
from faden_backend.services.marketplace.hardware import cluster_hardware
from faden_backend.services.nodes import payload_secrets
from faden_backend.settings import settings
from faden_backend.web.api.llm.dependencies import get_llm_service
from tests.golden.conftest import SealingFakeNodeControl, assert_golden
from tests.platform_fixtures import DGX_SPARK_PLATFORM
from tests.test_marketplace import GB10_MIB, QWEN3_8B_CONFIG

pytestmark = pytest.mark.anyio()

API = "/api/inference"
API_VERSION = "inference.fadenstack.com/v1alpha1"
WM_KEY = (1, 4242)


def _base_spec(**overrides: Any) -> dict[str, Any]:
    spec: dict[str, Any] = {
        "api_version": API_VERSION,
        "engine": {"name": "vllm", "config": {}},
        "scale": {"replicas": 1},
        "artifacts": {"source": "sync"},
        "service": {"path": "/v1"},
    }
    spec.update(overrides)
    return spec


def _compile(spec: dict[str, Any], *, desired_state: str = "active", watermark_key: tuple[int, int] | None = WM_KEY) -> dict[str, Any]:
    return compile_deployment(
        spec_data=spec,
        model_display_name="org/tiny-model",
        model_source="huggingface",
        hf_repo_id="org/tiny-model",
        hf_revision="main",
        desired_state=desired_state,
        watermark_key=watermark_key,
    )


# ── 1. compile__* ─────────────────────────────────────────────────────────


def test_compile_replicas_2() -> None:
    out = _compile(_base_spec(scale={"replicas": 2}))
    assert_golden("ray", "compile", "replicas_2", out)


def test_compile_autoscale_1_4() -> None:
    out = _compile(
        _base_spec(
            scale={"autoscale": {"min_replicas": 1, "max_replicas": 4}},
            extensions={"ray": {"target_ongoing_requests": 8}},
        )
    )
    assert_golden("ray", "compile", "autoscale_1_4", out)


def test_compile_stopped() -> None:
    out = _compile(_base_spec(scale={"replicas": 2}), desired_state="stopped")
    assert_golden("ray", "compile", "stopped", out)


def test_compile_tp_2() -> None:
    out = _compile(
        _base_spec(
            topology={"tensor_parallel_size": 2},
            resources={"replica": {"gpus": 2}},
        )
    )
    assert_golden("ray", "compile", "tp_2", out)


def test_compile_gpu_0_5() -> None:
    out = _compile(_base_spec(resources={"replica": {"gpus": 0.5}}))
    assert_golden("ray", "compile", "gpu_0_5", out)


def test_compile_prefix_affinity() -> None:
    out = _compile(
        _base_spec(
            scale={"replicas": 2},
            replica_routing={"strategy": "prefix_affinity"},
        )
    )
    assert_golden("ray", "compile", "prefix_affinity", out)


def test_compile_speculative_with_watermark() -> None:
    out = _compile(
        _base_spec(
            engine={
                "name": "vllm",
                "config": {
                    "speculative_config": {"method": "mtp", "num_speculative_tokens": 3},
                },
            }
        )
    )
    assert_golden("ray", "compile", "speculative_with_watermark", out)


def test_compile_watermark_off() -> None:
    out = _compile(
        _base_spec(engine={"name": "vllm", "config": {"watermark_config": False}})
    )
    assert_golden("ray", "compile", "watermark_off", out)


def test_compile_env_vars() -> None:
    out = _compile(
        _base_spec(
            extensions={
                "ray": {"runtime_env": {"env_vars": {"VLLM_LOGGING_LEVEL": "WARNING"}}}
            }
        )
    )
    assert_golden("ray", "compile", "env_vars", out)


def test_compile_embedding() -> None:
    out = _compile(
        _base_spec(
            engine={"name": "vllm", "config": {"runner": "pooling", "convert": "embed"}}
        )
    )
    assert_golden("ray", "compile", "embedding", out)


def test_compile_image_app() -> None:
    out = _compile(
        _base_spec(
            engine={"name": "diffusers", "config": {"num_inference_steps": 20}}
        )
    )
    assert_golden("ray", "compile", "image_app", out)


# ── 2. command__* and adopt__hash ─────────────────────────────────────────


def _fast_readiness(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ray_deployment, "_READINESS_POLL_SEC", 0.0)
    monkeypatch.setattr(ray_deployment, "_READINESS_PASS_BUDGET_SEC", 0.05)


def _run_serve_result(app_name: str) -> dict[str, Any]:
    return {"deleted": False, "ran": True, "app_name": app_name, "status": "ok"}


def _serve_status(app_name: str) -> dict[str, Any]:
    return {
        "alive": True,
        "serve": {
            "available": True,
            "active": True,
            "detail": None,
            "apps": {
                app_name: {
                    "name": app_name,
                    "status": "RUNNING",
                    "message": None,
                    "deployments": {
                        "LLMServer:org-tiny-model": {
                            "name": "LLMServer:org-tiny-model",
                            "status": "HEALTHY",
                            "num_replicas_ready": 1,
                            "num_replicas_pending": 0,
                            "message": "",
                        },
                        "OpenAiIngress": {
                            "name": "OpenAiIngress",
                            "status": "HEALTHY",
                            "num_replicas_ready": 1,
                            "num_replicas_pending": 0,
                            "message": "",
                        },
                    },
                }
            },
        },
    }


def _healthy_cluster_probe() -> dict[str, Any]:
    return {
        "alive": True,
        "version": "2.58.0",
        "num_nodes": 1,
        "nodes": [
            {
                "node_id": "head-node-fixed-id",
                "node_ip": "10.0.0.1",
                "state": "ALIVE",
                "alive": True,
                "is_head": True,
            }
        ],
        "total_gpus": 1.0,
        "available_gpus": 1.0,
        "cluster_address": "10.0.0.1:6379",
        "metrics": {
            "targets": [
                {"node_id": "head-node-fixed-id", "address": "10.0.0.1", "port": 40535}
            ]
        },
    }


async def _seed_ray_deployment(
    dbsession: AsyncSession,
    *,
    env_config: dict[str, Any] | None = None,
    spec: dict[str, Any] | None = None,
) -> tuple[InferenceDeployment, InfraNode]:
    cp = InferenceControlPlane(name="ray-cmd-cp", driver="ray")
    dbsession.add(cp)
    await dbsession.flush()
    node = InfraNode(
        agent_id="ray-head-01",
        host="10.0.0.1",
        status="healthy",
        capabilities_json=dict(DGX_SPARK_PLATFORM),
    )
    dbsession.add(node)
    await dbsession.flush()
    env = InferenceEnvironment(
        control_plane_id=cp.id,
        name="ray-cmd-env",
        head_node_id=node.id,
        status=EnvironmentStatus.READY.value,
        # The head's agent cannot run the model-TLS proxy here, and these records are about
        # the command, not the listener (see test_serve_listener_fail_closed.py).
        config_json={"artifacts": {"allow_remote_fetch": True}, "serve_open_listener": True, **(env_config or {})},
    )
    dbsession.add(env)
    await dbsession.flush()
    dbsession.add(
        InferenceEnvironmentNode(environment_id=env.id, node_id=node.id, role="head")
    )
    model = LLMModel(
        display_name="org/tiny-model",
        source=ModelSource.HUGGINGFACE,
        status=ModelStatus.AVAILABLE,
        hf_repo_id="org/tiny-model",
        hf_revision="main",
    )
    dbsession.add(model)
    await dbsession.flush()
    dep = InferenceDeployment(
        environment_id=env.id,
        model_id=model.id,
        name="ray-cmd-dep",
        spec_json=spec or _base_spec(),
    )
    dbsession.add(dep)
    await dbsession.flush()
    return dep, node


def _extract_watermark_config(payload: dict[str, Any]) -> dict[str, Any] | None:
    return payload["llm_serving_args"]["llm_configs"][0]["engine_kwargs"].get("watermark_config")


def _assert_sealed_key(stored_payload: dict[str, Any], expected_key: int) -> None:
    wm = _extract_watermark_config(stored_payload)
    assert isinstance(wm, dict), "expected watermark_config in stored RUN_SERVE_APP payload"
    assert "key_sealed" in wm and isinstance(wm["key_sealed"], str) and wm["key_sealed"]
    assert "key" not in wm
    opened = payload_secrets.for_machine(stored_payload)
    assert opened is not None
    opened_wm = _extract_watermark_config(opened)
    assert isinstance(opened_wm, dict) and opened_wm.get("key") == expected_key


async def test_command_vllm_0_31(
    dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fast_readiness(monkeypatch)
    monkeypatch.setattr(settings, "provenance_enabled", True)
    monkeypatch.setattr(settings, "provenance_watermark_keys", "1:4242")
    dep, _node = await _seed_ray_deployment(dbsession)
    app = f"faden-{dep.id}"
    fake = SealingFakeNodeControl(
        dbsession,
        result_json=_healthy_cluster_probe(),
        results={
            NodeCommandType.RUN_SERVE_APP.value: _run_serve_result(app),
            NodeCommandType.GET_RAY_SERVE_STATUS.value: _serve_status(app),
        },
    )
    await RayDriver().deployment_manager.reconcile_deployment(dbsession, dep, node_control=fake)
    runs = fake.by_type(NodeCommandType.RUN_SERVE_APP.value)
    assert len(runs) == 1
    stored_payload = runs[0].payload_json
    assert stored_payload is not None
    _assert_sealed_key(stored_payload, 4242)
    obs = dep.observed_status_json or {}
    assert_golden(
        "ray",
        "command",
        "vllm_0_31",
        {
            "payload": stored_payload,
            "applied_config_hash": obs.get("applied_config_hash"),
            "applied_shape_hash": obs.get("applied_shape_hash"),
            "applied_watermark": obs.get("applied_watermark"),
        },
    )


async def test_command_gb10_0_29(
    dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fast_readiness(monkeypatch)
    monkeypatch.setattr(settings, "provenance_enabled", True)
    monkeypatch.setattr(settings, "provenance_watermark_keys", "1:4242")
    dep, _node = await _seed_ray_deployment(
        dbsession,
        env_config={"runtime": "faden-ray-vllm-gb10-ray2.58-vllm0.29.0"},
    )
    app = f"faden-{dep.id}"
    fake = SealingFakeNodeControl(
        dbsession,
        result_json=_healthy_cluster_probe(),
        results={
            NodeCommandType.RUN_SERVE_APP.value: _run_serve_result(app),
            NodeCommandType.GET_RAY_SERVE_STATUS.value: _serve_status(app),
        },
    )
    await RayDriver().deployment_manager.reconcile_deployment(dbsession, dep, node_control=fake)
    runs = fake.by_type(NodeCommandType.RUN_SERVE_APP.value)
    assert len(runs) == 1
    stored_payload = runs[0].payload_json
    assert stored_payload is not None
    assert _extract_watermark_config(stored_payload) is None
    obs = dep.observed_status_json or {}
    assert_golden(
        "ray",
        "command",
        "gb10_0_29",
        {
            "payload": stored_payload,
            "applied_config_hash": obs.get("applied_config_hash"),
            "applied_shape_hash": obs.get("applied_shape_hash"),
            "applied_watermark": obs.get("applied_watermark"),
        },
    )


async def test_command_pinned_kept(
    dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fast_readiness(monkeypatch)
    monkeypatch.setattr(settings, "provenance_enabled", True)
    monkeypatch.setattr(settings, "provenance_watermark_keys", "1:4242")
    dep, _node = await _seed_ray_deployment(dbsession)
    app = f"faden-{dep.id}"
    fake = SealingFakeNodeControl(
        dbsession,
        result_json=_healthy_cluster_probe(),
        results={
            NodeCommandType.RUN_SERVE_APP.value: _run_serve_result(app),
            NodeCommandType.GET_RAY_SERVE_STATUS.value: _serve_status(app),
        },
    )
    mgr = RayDriver().deployment_manager
    await mgr.reconcile_deployment(dbsession, dep, node_control=fake)
    assert len(fake.by_type(NodeCommandType.RUN_SERVE_APP.value)) == 1

    # Rotate keys while keeping v1: the deployment keeps v1 and does not re-apply.
    monkeypatch.setattr(settings, "provenance_watermark_keys", "1:4242,2:5151")
    dep.generation += 1
    await mgr.reconcile_deployment(dbsession, dep, node_control=fake)
    runs = fake.by_type(NodeCommandType.RUN_SERVE_APP.value)
    assert len(runs) == 1
    stored_payload = runs[0].payload_json
    assert stored_payload is not None
    _assert_sealed_key(stored_payload, 4242)
    obs = dep.observed_status_json or {}
    assert_golden(
        "ray",
        "command",
        "pinned_kept",
        {
            "run_count": len(runs),
            "payload": stored_payload,
            "applied_config_hash": obs.get("applied_config_hash"),
            "applied_shape_hash": obs.get("applied_shape_hash"),
            "applied_watermark": obs.get("applied_watermark"),
        },
    )


async def test_command_pinned_removed(
    dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fast_readiness(monkeypatch)
    monkeypatch.setattr(settings, "provenance_enabled", True)
    monkeypatch.setattr(settings, "provenance_watermark_keys", "1:4242,2:5151")
    dep, _node = await _seed_ray_deployment(dbsession)
    # Pretend the deployment was previously applied with v1, then v1 is removed from the key ring.
    app = f"faden-{dep.id}"
    fake = SealingFakeNodeControl(
        dbsession,
        result_json=_healthy_cluster_probe(),
        results={
            NodeCommandType.RUN_SERVE_APP.value: _run_serve_result(app),
            NodeCommandType.GET_RAY_SERVE_STATUS.value: _serve_status(app),
        },
    )
    mgr = RayDriver().deployment_manager
    monkeypatch.setattr(settings, "provenance_watermark_keys", "1:4242")
    await mgr.reconcile_deployment(dbsession, dep, node_control=fake)
    assert len(fake.by_type(NodeCommandType.RUN_SERVE_APP.value)) == 1

    monkeypatch.setattr(settings, "provenance_watermark_keys", "2:5151")
    dep.generation += 1
    await mgr.reconcile_deployment(dbsession, dep, node_control=fake)
    runs = fake.by_type(NodeCommandType.RUN_SERVE_APP.value)
    assert len(runs) == 2
    stored_payload = runs[-1].payload_json
    assert stored_payload is not None
    _assert_sealed_key(stored_payload, 5151)
    obs = dep.observed_status_json or {}
    assert_golden(
        "ray",
        "command",
        "pinned_removed",
        {
            "run_count": len(runs),
            "payload": stored_payload,
            "applied_config_hash": obs.get("applied_config_hash"),
            "applied_shape_hash": obs.get("applied_shape_hash"),
            "applied_watermark": obs.get("applied_watermark"),
        },
    )


async def test_command_provenance_off(
    dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fast_readiness(monkeypatch)
    monkeypatch.setattr(settings, "provenance_enabled", False)
    monkeypatch.setattr(settings, "provenance_watermark_keys", "1:4242")
    dep, _node = await _seed_ray_deployment(dbsession)
    app = f"faden-{dep.id}"
    fake = SealingFakeNodeControl(
        dbsession,
        result_json=_healthy_cluster_probe(),
        results={
            NodeCommandType.RUN_SERVE_APP.value: _run_serve_result(app),
            NodeCommandType.GET_RAY_SERVE_STATUS.value: _serve_status(app),
        },
    )
    await RayDriver().deployment_manager.reconcile_deployment(dbsession, dep, node_control=fake)
    runs = fake.by_type(NodeCommandType.RUN_SERVE_APP.value)
    assert len(runs) == 1
    stored_payload = runs[0].payload_json
    assert stored_payload is not None
    assert _extract_watermark_config(stored_payload) is None
    obs = dep.observed_status_json or {}
    assert_golden(
        "ray",
        "command",
        "provenance_off",
        {
            "payload": stored_payload,
            "applied_config_hash": obs.get("applied_config_hash"),
            "applied_shape_hash": obs.get("applied_shape_hash"),
            "applied_watermark": obs.get("applied_watermark"),
        },
    )


async def test_command_embedding(
    dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fast_readiness(monkeypatch)
    monkeypatch.setattr(settings, "provenance_enabled", True)
    monkeypatch.setattr(settings, "provenance_watermark_keys", "1:4242")
    dep, _node = await _seed_ray_deployment(
        dbsession,
        spec=_base_spec(engine={"name": "vllm", "config": {"runner": "pooling", "convert": "embed"}}),
    )
    app = f"faden-{dep.id}"
    fake = SealingFakeNodeControl(
        dbsession,
        result_json=_healthy_cluster_probe(),
        results={
            NodeCommandType.RUN_SERVE_APP.value: _run_serve_result(app),
            NodeCommandType.GET_RAY_SERVE_STATUS.value: _serve_status(app),
        },
    )
    await RayDriver().deployment_manager.reconcile_deployment(dbsession, dep, node_control=fake)
    runs = fake.by_type(NodeCommandType.RUN_SERVE_APP.value)
    assert len(runs) == 1
    stored_payload = runs[0].payload_json
    assert stored_payload is not None
    assert _extract_watermark_config(stored_payload) is None
    obs = dep.observed_status_json or {}
    assert_golden(
        "ray",
        "command",
        "embedding",
        {
            "payload": stored_payload,
            "applied_config_hash": obs.get("applied_config_hash"),
            "applied_shape_hash": obs.get("applied_shape_hash"),
            "applied_watermark": obs.get("applied_watermark"),
        },
    )


def test_adopt_hash() -> None:
    recovered = takeover.RecoveredDeployment(
        app_name="faden-00000000-0000-4000-8000-000000000001",
        deployment_id="00000000-0000-4000-8000-000000000001",
        model_id="org-tiny-model",
        model_source="org/tiny-model",
        hf_repo_id="org/tiny-model",
        spec=_base_spec(scale={"replicas": 2}),
    )
    model = SimpleNamespace(
        display_name="org/tiny-model",
        source="huggingface",
        hf_repo_id="org/tiny-model",
        hf_revision="main",
    )
    args = takeover.serving_args(recovered, model)
    assert_golden(
        "ray",
        "adopt",
        "hash",
        {
            "serving_args": args,
            "config_hash": takeover.config_hash(args),
        },
    )


# ── 3. api__* ─────────────────────────────────────────────────────────────


async def _create_cp(client: AsyncClient, *, name: str = "ray-cp", driver: str = "ray") -> dict[str, Any]:
    r = await client.post(f"{API}/control-planes", json={"name": name, "driver": driver})
    assert r.status_code == 201, r.text
    return r.json()


async def _create_model(dbsession: AsyncSession) -> LLMModel:
    model = LLMModel(
        display_name="org/tiny-model",
        source=ModelSource.HUGGINGFACE,
        status=ModelStatus.AVAILABLE,
        hf_repo_id="org/tiny-model",
        hf_revision="main",
    )
    dbsession.add(model)
    await dbsession.flush()
    return model


async def _create_node(
    dbsession: AsyncSession,
    *,
    agent_id: str,
    host: str = "10.0.0.1",
    caps: dict[str, Any] | None = None,
) -> InfraNode:
    node = InfraNode(
        agent_id=agent_id,
        host=host,
        status="healthy",
        capabilities_json=dict(caps) if caps is not None else {},
    )
    dbsession.add(node)
    await dbsession.flush()
    return node


async def test_api_env_create_ray(
    golden_authed_app: FastAPI, client: AsyncClient,
) -> None:
    cp = await _create_cp(client, name="ray-api-cp")
    r = await client.post(
        f"{API}/environments",
        json={"control_plane_id": cp["id"], "name": "ray-api-env"},
    )
    assert_golden("ray", "api", "env_create_ray", {"status": r.status_code, "body": r.json()})


async def test_api_env_create_refused_config(
    golden_authed_app: FastAPI, client: AsyncClient,
) -> None:
    cp = await _create_cp(client, name="ray-refused-cp")
    r = await client.post(
        f"{API}/environments",
        json={
            "control_plane_id": cp["id"],
            "name": "ray-refused-env",
            "config": {"dashboard_host": "192.0.2.99"},
        },
    )
    assert_golden(
        "ray", "api", "env_create_refused_config", {"status": r.status_code, "body": r.json()}
    )


async def test_api_env_patch_refused_config(
    golden_authed_app: FastAPI, client: AsyncClient,
) -> None:
    cp = await _create_cp(client, name="ray-patch-cp")
    env = (
        await client.post(
            f"{API}/environments",
            json={"control_plane_id": cp["id"], "name": "ray-patch-env"},
        )
    ).json()
    r = await client.patch(
        f"{API}/environments/{env['id']}",
        json={"config": {"node_env_vars": {"RAY_AUTH_TOKEN": "forbid"}}},
    )
    assert_golden(
        "ray", "api", "env_patch_refused_config", {"status": r.status_code, "body": r.json()}
    )


async def test_api_env_add_node_ray_tls_refused(
    golden_authed_app: FastAPI, client: AsyncClient, dbsession: AsyncSession,
) -> None:
    cp = await _create_cp(client, name="ray-tls-cp")
    env = (
        await client.post(
            f"{API}/environments",
            json={"control_plane_id": cp["id"], "name": "ray-tls-env"},
        )
    ).json()
    # A bare node with no ray_tls capability is refused on a Ray TLS cluster.
    node = await _create_node(dbsession, agent_id="old-node", caps={"machine": "x86_64"})
    r = await client.post(
        f"{API}/environments/{env['id']}/nodes",
        json={"node_id": str(node.id), "role": "head"},
    )
    assert_golden(
        "ray", "api", "env_add_node_ray_tls_refused", {"status": r.status_code, "body": r.json()}
    )


async def test_api_env_plan(
    golden_authed_app: FastAPI, client: AsyncClient, dbsession: AsyncSession,
) -> None:
    cp = await _create_cp(client, name="ray-plan-cp")
    env = (
        await client.post(
            f"{API}/environments",
            json={
                "control_plane_id": cp["id"],
                "name": "ray-plan-env",
                "config": {"ray_tls": False},
            },
        )
    ).json()
    node = await _create_node(dbsession, agent_id="spark-plan-01", caps=DGX_SPARK_PLATFORM)
    added = await client.post(
        f"{API}/environments/{env['id']}/nodes",
        json={"node_id": str(node.id), "role": "head"},
    )
    assert added.status_code == 201
    r = await client.post(f"{API}/environments/{env['id']}/plan", params={"validate": "false"})
    assert_golden("ray", "api", "env_plan", {"status": r.status_code, "body": r.json()})


async def _create_ray_env(client: AsyncClient, *, cp_name: str, env_name: str, config: dict[str, Any] | None = None) -> dict[str, Any]:
    cp = await _create_cp(client, name=cp_name)
    body: dict[str, Any] = {"control_plane_id": cp["id"], "name": env_name}
    if config is not None:
        body["config"] = config
    r = await client.post(f"{API}/environments", json=body)
    assert r.status_code == 201, r.text
    return r.json()


async def test_api_deploy_create_ray(
    golden_authed_app: FastAPI, client: AsyncClient, dbsession: AsyncSession,
) -> None:
    env = await _create_ray_env(client, cp_name="ray-dep-cp", env_name="ray-dep-env", config={"ray_tls": False})
    model = await _create_model(dbsession)
    created = await client.post(
        f"{API}/deployments",
        json={
            "environment_id": env["id"],
            "model_id": str(model.id),
            "name": "ray-dep-01",
            "spec": _base_spec(),
        },
    )
    assert_golden(
        "ray", "api", "deploy_create_ray", {"status": created.status_code, "body": created.json()}
    )


async def test_api_deploy_patch_ray(
    golden_authed_app: FastAPI, client: AsyncClient, dbsession: AsyncSession,
) -> None:
    env = await _create_ray_env(client, cp_name="ray-dep-patch-cp", env_name="ray-dep-patch-env", config={"ray_tls": False})
    model = await _create_model(dbsession)
    created = await client.post(
        f"{API}/deployments",
        json={
            "environment_id": env["id"],
            "model_id": str(model.id),
            "name": "ray-dep-02",
            "spec": _base_spec(),
        },
    )
    assert created.status_code == 201
    dep_id = created.json()["id"]
    patched = await client.patch(
        f"{API}/deployments/{dep_id}",
        json={"spec": _base_spec(scale={"replicas": 2})},
    )
    assert_golden(
        "ray", "api", "deploy_patch_ray", {"status": patched.status_code, "body": patched.json()}
    )


async def test_api_deploy_patch_unknown(
    golden_authed_app: FastAPI, client: AsyncClient,
) -> None:
    r = await client.patch(
        f"{API}/deployments/{uuid.uuid4()}",
        json={"spec": _base_spec()},
    )
    assert_golden(
        "ray", "api", "deploy_patch_unknown", {"status": r.status_code, "body": r.json()}
    )


async def test_api_runtime_get(
    golden_authed_app: FastAPI, client: AsyncClient, dbsession: AsyncSession,
) -> None:
    cp = await _create_cp(client, name="ray-rt-cp")
    env = (
        await client.post(
            f"{API}/environments",
            json={
                "control_plane_id": cp["id"],
                "name": "ray-rt-env",
                "config": {"ray_tls": False},
            },
        )
    ).json()
    node = await _create_node(dbsession, agent_id="spark-rt-01", caps=DGX_SPARK_PLATFORM)
    added = await client.post(
        f"{API}/environments/{env['id']}/nodes",
        json={"node_id": str(node.id), "role": "head"},
    )
    assert added.status_code == 201
    r = await client.get(f"{API}/environments/{env['id']}/runtime")
    assert_golden("ray", "api", "runtime_get", {"status": r.status_code, "body": r.json()})


# ── 4. order__* (K1: which error wins) ───────────────────────────────────


async def test_order_patch_refused_config_and_bad_desired_state(
    golden_authed_app: FastAPI, client: AsyncClient,
) -> None:
    cp = await _create_cp(client, name="order-patch-cp")
    env = (
        await client.post(
            f"{API}/environments",
            json={"control_plane_id": cp["id"], "name": "order-patch-env"},
        )
    ).json()
    r = await client.patch(
        f"{API}/environments/{env['id']}",
        json={
            "config": {"dashboard_host": "192.0.2.99"},
            "desired_state": "bogus",
        },
    )
    assert_golden(
        "ray",
        "order",
        "patch_refused_config_and_bad_desired_state",
        {"status": r.status_code, "body": r.json()},
    )


async def test_order_create_refused_config_and_taken_name(
    golden_authed_app: FastAPI, client: AsyncClient,
) -> None:
    cp = await _create_cp(client, name="order-create-cp")
    first = await client.post(
        f"{API}/environments",
        json={"control_plane_id": cp["id"], "name": "taken-env-name"},
    )
    assert first.status_code == 201
    r = await client.post(
        f"{API}/environments",
        json={
            "control_plane_id": cp["id"],
            "name": "taken-env-name",
            "config": {"serve_http_host": "192.0.2.99"},
        },
    )
    assert_golden(
        "ray",
        "order",
        "create_refused_config_and_taken_name",
        {"status": r.status_code, "body": r.json()},
    )


async def test_order_add_node_member_already_and_ray_tls_refused(
    golden_authed_app: FastAPI, client: AsyncClient, dbsession: AsyncSession,
) -> None:
    cp = await _create_cp(client, name="order-node-cp")
    env = (
        await client.post(
            f"{API}/environments",
            json={
                "control_plane_id": cp["id"],
                "name": "order-node-env",
                "config": {"ray_tls": False},
            },
        )
    ).json()
    node = await _create_node(dbsession, agent_id="order-node-01", caps={"machine": "x86_64"})
    first = await client.post(
        f"{API}/environments/{env['id']}/nodes",
        json={"node_id": str(node.id), "role": "head"},
    )
    assert first.status_code == 201
    # Turn Ray TLS on, then try adding the same node again: Ray TLS refusal runs before duplicate-member insert.
    env_row = await dbsession.get(InferenceEnvironment, uuid.UUID(env["id"]))
    assert env_row is not None
    env_row.config_json = {**(env_row.config_json or {}), "ray_tls": True}
    await dbsession.flush()

    r = await client.post(
        f"{API}/environments/{env['id']}/nodes",
        json={"node_id": str(node.id), "role": "worker"},
    )
    assert_golden(
        "ray",
        "order",
        "add_node_member_already_and_ray_tls_refused",
        {"status": r.status_code, "body": r.json()},
    )


async def _bind_operator(dbsession: AsyncSession, fastapi_app: FastAPI) -> User:
    rbac = RbacDAO(dbsession)
    await rbac.seed_defaults()
    user = User(
        email=f"operator-{uuid.uuid4().hex[:8]}@test.local",
        hashed_password="x",
        is_verified=True,
        is_active=True,
        is_superuser=False,
    )
    dbsession.add(user)
    await dbsession.flush()
    role = await rbac.get_role_by_name("operator")
    assert role is not None
    await rbac.assign_role(user.id, role.id)
    fastapi_app.dependency_overrides[current_active_user] = lambda: user
    return user


async def _seed_operator_ray_env(
    dbsession: AsyncSession, fastapi_app: FastAPI, *, name: str
) -> tuple[InferenceEnvironment, LLMModel]:
    await _bind_operator(dbsession, fastapi_app)
    cp = InferenceControlPlane(name=f"cp-{name}", driver="ray")
    dbsession.add(cp)
    await dbsession.flush()
    env = InferenceEnvironment(control_plane_id=cp.id, name=name, config_json={"ray_tls": False})
    dbsession.add(env)
    await dbsession.flush()
    model = await _create_model(dbsession)
    return env, model


async def test_order_deploy_invalid_spec_on_ray(
    fastapi_app: FastAPI, client: AsyncClient, dbsession: AsyncSession,
) -> None:
    env, model = await _seed_operator_ray_env(dbsession, fastapi_app, name="order-invalid-env")
    # Invalid spec + guarded engine setting: validate_spec wins over _guard_spec.
    r = await client.post(
        f"{API}/deployments",
        json={
            "environment_id": str(env.id),
            "model_id": str(model.id),
            "name": "invalid-dep",
            "spec": {
                "api_version": "inference.fadenstack.com/v999",
                "engine": {"name": "vllm", "config": {"trust_remote_code": True}},
            },
        },
    )
    assert_golden(
        "ray",
        "order",
        "deploy_invalid_spec_on_ray",
        {"status": r.status_code, "body": r.json()},
    )


async def test_order_deploy_guarded_spec_on_ray(
    fastapi_app: FastAPI, client: AsyncClient, dbsession: AsyncSession,
) -> None:
    env, model = await _seed_operator_ray_env(dbsession, fastapi_app, name="order-guarded-env")
    existing = await client.post(
        f"{API}/deployments",
        json={
            "environment_id": str(env.id),
            "model_id": str(model.id),
            "name": "taken-dep-name",
            "spec": _base_spec(),
        },
    )
    assert existing.status_code == 201, existing.text
    # Guarded engine setting + taken deployment name: _guard_spec (403) wins over taken name (409).
    r = await client.post(
        f"{API}/deployments",
        json={
            "environment_id": str(env.id),
            "model_id": str(model.id),
            "name": "taken-dep-name",
            "spec": _base_spec(engine={"name": "vllm", "config": {"trust_remote_code": True}}),
        },
    )
    assert_golden(
        "ray",
        "order",
        "deploy_guarded_spec_on_ray",
        {"status": r.status_code, "body": r.json()},
    )


# ── 5. Force delete (K2) ──────────────────────────────────────────────────


async def _seed_ray_dep_for_force(
    client: AsyncClient, dbsession: AsyncSession, *, tag: str
) -> dict[str, Any]:
    env = await _create_ray_env(
        client, cp_name=f"force-{tag}-cp", env_name=f"force-{tag}-env", config={"ray_tls": False}
    )
    model = await _create_model(dbsession)
    r = await client.post(
        f"{API}/deployments",
        json={
            "environment_id": env["id"],
            "model_id": str(model.id),
            "name": f"force-{tag}-dep",
            "spec": _base_spec(),
        },
    )
    assert r.status_code == 201, r.text
    return r.json()


async def test_api_force_ray_live(
    golden_authed_app: FastAPI, client: AsyncClient, dbsession: AsyncSession,
) -> None:
    dep = await _seed_ray_dep_for_force(client, dbsession, tag="live")
    live = await client.delete(f"{API}/deployments/{dep['id']}", params={"force": "true"})
    assert_golden(
        "ray", "api", "force_ray_live", {"status": live.status_code, "body": live.json()}
    )


async def test_api_force_ray_deleted(
    golden_authed_app: FastAPI, client: AsyncClient, dbsession: AsyncSession,
) -> None:
    dep = await _seed_ray_dep_for_force(client, dbsession, tag="deleted")
    soft = await client.delete(f"{API}/deployments/{dep['id']}")
    assert soft.status_code == 204
    deleted = await client.delete(f"{API}/deployments/{dep['id']}", params={"force": "true"})
    assert_golden(
        "ray", "api", "force_ray_deleted", {"status": deleted.status_code, "body": deleted.json()}
    )


async def test_api_force_no_environment(
    golden_authed_app: FastAPI,
    client: AsyncClient,
    dbsession: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cp = await _create_cp(client, name="force-noenv-cp")
    env = (
        await client.post(
            f"{API}/environments",
            json={
                "control_plane_id": cp["id"],
                "name": "force-noenv-env",
                "config": {"ray_tls": False},
            },
        )
    ).json()
    model = await _create_model(dbsession)
    dep = (
        await client.post(
            f"{API}/deployments",
            json={
                "environment_id": env["id"],
                "model_id": str(model.id),
                "name": "force-noenv-dep",
                "spec": _base_spec(),
            },
        )
    ).json()

    # Simulate a missing environment row when force-delete looks it up.
    async def _missing_env(self: EnvironmentDAO, environment_id: uuid.UUID) -> None:
        return None

    monkeypatch.setattr(EnvironmentDAO, "get", _missing_env)
    r = await client.delete(f"{API}/deployments/{dep['id']}", params={"force": "true"})
    assert_golden(
        "ray", "api", "force_no_environment", {"status": r.status_code, "body": r.json()}
    )


# ── 6. unregistered__* (driver="vllm") ────────────────────────────────────


async def _seed_unreg_env(client: AsyncClient, *, tag: str) -> dict[str, Any]:
    cp = await _create_cp(client, name=f"unreg-{tag}-cp", driver="vllm")
    r = await client.post(
        f"{API}/environments",
        json={"control_plane_id": cp["id"], "name": f"unreg-{tag}-env"},
    )
    assert r.status_code == 201, r.text
    return r.json()


async def test_unregistered_env_create(
    golden_authed_app: FastAPI, client: AsyncClient,
) -> None:
    cp = await _create_cp(client, name="unreg-create-cp", driver="vllm")
    r = await client.post(
        f"{API}/environments",
        json={"control_plane_id": cp["id"], "name": "unreg-create-env"},
    )
    assert_golden(
        "ray", "unregistered", "env_create", {"status": r.status_code, "body": r.json()}
    )


async def test_unregistered_env_patch_config(
    golden_authed_app: FastAPI, client: AsyncClient,
) -> None:
    env = await _seed_unreg_env(client, tag="patch")
    r = await client.patch(
        f"{API}/environments/{env['id']}",
        json={"config": {"dashboard_host": "192.0.2.99"}},
    )
    assert_golden(
        "ray", "unregistered", "env_patch_config", {"status": r.status_code, "body": r.json()}
    )


async def test_unregistered_env_add_node(
    golden_authed_app: FastAPI, client: AsyncClient, dbsession: AsyncSession,
) -> None:
    env = await _seed_unreg_env(client, tag="addnode")
    node = await _create_node(dbsession, agent_id="unreg-node", caps=DGX_SPARK_PLATFORM)
    r = await client.post(
        f"{API}/environments/{env['id']}/nodes",
        json={"node_id": str(node.id), "role": "head"},
    )
    assert_golden(
        "ray", "unregistered", "env_add_node", {"status": r.status_code, "body": r.json()}
    )


async def test_unregistered_planner(
    golden_authed_app: FastAPI, client: AsyncClient, dbsession: AsyncSession,
) -> None:
    env = await _seed_unreg_env(client, tag="plan")
    node = await _create_node(dbsession, agent_id="unreg-plan-node", caps=DGX_SPARK_PLATFORM)
    added = await client.post(
        f"{API}/environments/{env['id']}/nodes",
        json={"node_id": str(node.id), "role": "head"},
    )
    assert added.status_code == 201
    r = await client.post(f"{API}/environments/{env['id']}/plan", params={"validate": "false"})
    assert_golden(
        "ray", "unregistered", "planner", {"status": r.status_code, "body": r.json()}
    )


async def test_unregistered_deploy(
    golden_authed_app: FastAPI, client: AsyncClient, dbsession: AsyncSession,
) -> None:
    env = await _seed_unreg_env(client, tag="deploy")
    model = await _create_model(dbsession)
    r = await client.post(
        f"{API}/deployments",
        json={
            "environment_id": env["id"],
            "model_id": str(model.id),
            "name": "unreg-dep",
            "spec": _base_spec(),
        },
    )
    assert_golden(
        "ray", "unregistered", "deploy", {"status": r.status_code, "body": r.json()}
    )


async def test_unregistered_force(
    golden_authed_app: FastAPI, client: AsyncClient, dbsession: AsyncSession,
) -> None:
    env = await _seed_unreg_env(client, tag="force")
    model = await _create_model(dbsession)
    dep = (
        await client.post(
            f"{API}/deployments",
            json={
                "environment_id": env["id"],
                "model_id": str(model.id),
                "name": "unreg-force-dep",
                "spec": _base_spec(),
            },
        )
    ).json()
    r = await client.delete(f"{API}/deployments/{dep['id']}", params={"force": "true"})
    assert_golden(
        "ray", "unregistered", "force", {"status": r.status_code, "body": r.json()}
    )


async def test_unregistered_reconcile(
    golden_authed_app: FastAPI, client: AsyncClient, dbsession: AsyncSession,
) -> None:
    env = await _seed_unreg_env(client, tag="rec")
    model = await _create_model(dbsession)
    dep = (
        await client.post(
            f"{API}/deployments",
            json={
                "environment_id": env["id"],
                "model_id": str(model.id),
                "name": "unreg-rec-dep",
                "spec": _base_spec(),
            },
        )
    ).json()
    env_row = await dbsession.get(InferenceEnvironment, uuid.UUID(env["id"]))
    dep_row = await dbsession.get(InferenceDeployment, uuid.UUID(dep["id"]))
    assert env_row is not None and dep_row is not None
    ctx = ReconciliationContext(
        session=dbsession,
        control_planes=ControlPlaneService(dbsession),
        environments=EnvironmentService(dbsession),
        deployments=DeploymentService(dbsession),
    )
    env_rec = await reconciliation.reconcile_environment(ctx, env_row)
    dep_rec = await reconciliation.reconcile_deployment(ctx, dep_row)
    assert_golden(
        "ray",
        "unregistered",
        "reconcile",
        {"environment": env_rec, "deployment": dep_rec},
    )


# ── 7. reconcile__* ───────────────────────────────────────────────────────


async def test_reconcile_ray_pass(
    dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from faden_backend.services.llm import monitoring

    cp = InferenceControlPlane(name="rec-ray-cp", driver="ray")
    dbsession.add(cp)
    await dbsession.flush()
    node = await _create_node(
        dbsession, agent_id="rec-ray-head", host="10.0.0.1", caps=DGX_SPARK_PLATFORM
    )
    env = InferenceEnvironment(
        control_plane_id=cp.id,
        name="rec-ray-env",
        head_node_id=node.id,
        desired_state="running",
        config_json={"ray_tls": False},
        observed_status_json={
            "resolved_fabric": {
                "node_bindings": {str(node.id): {"node_id": str(node.id), "ip": node.host}},
            },
        },
    )
    dbsession.add(env)
    await dbsession.flush()
    dbsession.add(
        InferenceEnvironmentNode(environment_id=env.id, node_id=node.id, role="head")
    )
    await dbsession.flush()

    recorded_targets: list[dict[str, Any]] = []
    provisioned: list[dict[str, Any]] = []

    class _FakeMonitoring:
        async def sync_ray_targets(
            self, *, environment_id: uuid.UUID, environment_name: str, targets: list[dict[str, Any]]
        ) -> None:
            recorded_targets.append(
                {
                    "environment_id": str(environment_id),
                    "environment_name": environment_name,
                    "targets": targets,
                }
            )

        async def provision_environment(
            self,
            *,
            environment_id: uuid.UUID,
            environment_name: str,
            models: list[str] | None = None,
        ) -> None:
            provisioned.append(
                {
                    "environment_id": str(environment_id),
                    "environment_name": environment_name,
                    "models": models,
                }
            )

        async def remove_ray_targets(self, environment_id: uuid.UUID) -> None:
            pass

    monkeypatch.setattr(monitoring, "get_monitoring_provisioner", lambda: _FakeMonitoring())

    ctx = ReconciliationContext(
        session=dbsession,
        control_planes=ControlPlaneService(dbsession),
        environments=EnvironmentService(dbsession),
        deployments=DeploymentService(dbsession),
    )
    ctx._node_control = SealingFakeNodeControl(  # noqa: SLF001
        dbsession,
        result_json=_healthy_cluster_probe(),
        results={
            NodeCommandType.ENSURE_RAY_RUNTIME.value: {"installed": True, "version": "2.58.0"},
            NodeCommandType.START_RAY_HEAD.value: {"started": True},
        },
    )

    result = await reconciliation.reconcile_environment(ctx, env)
    members = (
        await dbsession.execute(
            select(InferenceEnvironmentNode).where(
                InferenceEnvironmentNode.environment_id == env.id
            )
        )
    ).scalars().all()
    assert members[0].member_status == "alive"
    assert members[0].joined_at is not None
    assert recorded_targets, "expected Prometheus targets to be synced"
    assert_golden(
        "ray",
        "reconcile",
        "ray_pass",
        {
            "result": result,
            "members": [
                {
                    "node_id": str(m.node_id),
                    "role": m.role,
                    "member_status": m.member_status,
                    "joined_at": m.joined_at.isoformat() if m.joined_at else None,
                }
                for m in members
            ],
            "prometheus_targets": recorded_targets,
            "provisioned": provisioned,
        },
    )


async def test_reconcile_ray_raising(
    dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from faden_backend.services.inference.drivers.ray.environment import RayEnvironmentManager
    from faden_backend.services.llm import monitoring

    cp = InferenceControlPlane(name="rec-raise-cp", driver="ray")
    dbsession.add(cp)
    await dbsession.flush()
    node = await _create_node(
        dbsession, agent_id="rec-raise-head", host="10.0.0.1", caps=DGX_SPARK_PLATFORM
    )
    env = InferenceEnvironment(
        control_plane_id=cp.id,
        name="rec-raise-env",
        head_node_id=node.id,
        desired_state="running",
        config_json={"ray_tls": False},
    )
    dbsession.add(env)
    await dbsession.flush()
    dbsession.add(
        InferenceEnvironmentNode(environment_id=env.id, node_id=node.id, role="head")
    )
    await dbsession.flush()

    synced: list[Any] = []

    class _FakeMonitoring:
        async def sync_ray_targets(self, **kwargs: Any) -> None:
            synced.append(kwargs)

        async def provision_environment(self, **kwargs: Any) -> None:
            pass

    monkeypatch.setattr(monitoring, "get_monitoring_provisioner", lambda: _FakeMonitoring())

    async def _boom(self: Any, session: Any, environment: Any, *, node_control: Any = None) -> None:
        raise RuntimeError("simulated driver failure")

    monkeypatch.setattr(RayEnvironmentManager, "reconcile_environment", _boom)

    ctx = ReconciliationContext(
        session=dbsession,
        control_planes=ControlPlaneService(dbsession),
        environments=EnvironmentService(dbsession),
        deployments=DeploymentService(dbsession),
    )
    ctx._node_control = SimpleNamespace()  # noqa: SLF001

    raised: dict[str, str] | None = None
    try:
        await reconciliation.reconcile_environment(ctx, env)
    except RuntimeError as exc:
        raised = {"type": type(exc).__name__, "message": str(exc)}

    members = (
        await dbsession.execute(
            select(InferenceEnvironmentNode).where(
                InferenceEnvironmentNode.environment_id == env.id
            )
        )
    ).scalars().all()
    assert_golden(
        "ray",
        "reconcile",
        "ray_raising",
        {
            "raised": raised,
            "members": [
                {
                    "node_id": str(m.node_id),
                    "member_status": m.member_status,
                    "joined_at": m.joined_at.isoformat() if m.joined_at else None,
                }
                for m in members
            ],
            "prometheus_synced": synced,
        },
    )


# ── 8. Marketplace (K5, byte for byte) ────────────────────────────────────


@pytest.fixture()
def _fake_hub(monkeypatch: pytest.MonkeyPatch) -> None:
    hub.clear_cache()
    card = hub.card_from_dict(
        {
            "id": "Qwen/Qwen3-8B",
            "pipeline_tag": "text-generation",
            "tags": ["safetensors", "qwen3", "license:apache-2.0"],
            "downloads": 5,
            "likes": 1,
            "safetensors_parameters": {"BF16": 8_190_735_360},
            "config": {
                "architectures": ["Qwen3ForCausalLM"],
                "model_type": "qwen3",
                "tokenizer_config": {"chat_template": "tools"},
            },
            "card": {"license": "apache-2.0"},
            "siblings": [],
        }
    )

    async def _search(self: Any, query: str = "", **_: Any) -> list[dict[str, Any]]:
        return [dict(card)]

    async def _cards_for(self: Any, repos: list[str]) -> dict[str, dict[str, Any]]:
        return {"Qwen/Qwen3-8B": dict(card)} if "Qwen/Qwen3-8B" in repos else {}

    async def _detail(self: Any, repo_id: str) -> dict[str, Any]:
        arch = facts.architecture_from_config(QWEN3_8B_CONFIG)
        return {
            **card,
            "architecture_facts": arch.to_dict(),
            "max_context": 40960,
            "kv_bytes_per_token": arch.kv_bytes_per_token(),
            "needs_remote_code": False,
            "files": [],
        }

    async def _recipe_for(repo_id: str, *, accelerator: str | None = None, **_: Any) -> Any:
        return None

    monkeypatch.setattr(hub.HubClient, "search", _search)
    monkeypatch.setattr(hub.HubClient, "cards_for", _cards_for)
    monkeypatch.setattr(hub.HubClient, "detail", _detail)
    monkeypatch.setattr(recipes, "recipe_for", _recipe_for)


async def _seed_dgx_cluster(dbsession: AsyncSession) -> str:
    plane = InferenceControlPlane(name="mkt-ray-cp", driver="ray", status="pending", config_json={})
    dbsession.add(plane)
    await dbsession.flush()
    env = InferenceEnvironment(
        control_plane_id=plane.id,
        name="dgx-pair",
        status="ready",
        desired_state="running",
        config_json={},
        capabilities_json={},
        observed_status_json={},
    )
    dbsession.add(env)
    await dbsession.flush()
    for idx, used in enumerate((104_000, 6_949)):
        node = InfraNode(
            agent_id=f"spark-{idx}",
            host=f"10.0.0.{idx + 1}",
            status="healthy",
            capabilities_json={
                "machine": "aarch64",
                "gpu_vendor": "nvidia",
                "gpu_count": 1,
                "gpu": {"vendor": "nvidia", "devices": [{"compute_capability": "12.1"}]},
            },
        )
        dbsession.add(node)
        await dbsession.flush()
        dbsession.add(
            InferenceEnvironmentNode(environment_id=env.id, node_id=node.id, role="worker")
        )
        await NodeControlDAO(dbsession).upsert_inventory_snapshot(
            node_id=node.id,
            inventory_json={},
            utilization_json={
                "gpu": {
                    "devices": [
                        {
                            "name": "NVIDIA GB10",
                            "memory_total_mib": GB10_MIB,
                            "memory_used_mib": used,
                        }
                    ]
                }
            },
        )
    await dbsession.flush()
    return str(env.id)


async def test_market_cluster_hardware(
    dbsession: AsyncSession,
) -> None:
    await _seed_dgx_cluster(dbsession)
    hw = [c.to_dict() for c in await cluster_hardware(dbsession)]
    assert_golden("ray", "market", "cluster_hardware", hw)


async def test_market_clusters(
    golden_authed_app: FastAPI, client: AsyncClient, dbsession: AsyncSession,
) -> None:
    await _seed_dgx_cluster(dbsession)
    r = await client.get("/api/llm/marketplace/clusters")
    assert_golden("ray", "market", "clusters", {"status": r.status_code, "body": r.json()})


async def test_market_recommended(
    golden_authed_app: FastAPI, client: AsyncClient, dbsession: AsyncSession, _fake_hub: None,
) -> None:
    env_id = await _seed_dgx_cluster(dbsession)
    r = await client.get("/api/llm/marketplace/recommended", params={"cluster_id": env_id})
    assert_golden("ray", "market", "recommended", {"status": r.status_code, "body": r.json()})


async def test_market_search(
    golden_authed_app: FastAPI, client: AsyncClient, dbsession: AsyncSession, _fake_hub: None,
) -> None:
    env_id = await _seed_dgx_cluster(dbsession)
    r = await client.get("/api/llm/marketplace/search", params={"q": "qwen", "cluster_id": env_id})
    assert_golden("ray", "market", "search", {"status": r.status_code, "body": r.json()})


async def test_market_model_detail(
    golden_authed_app: FastAPI, client: AsyncClient, dbsession: AsyncSession, _fake_hub: None,
) -> None:
    env_id = await _seed_dgx_cluster(dbsession)
    r = await client.get(
        "/api/llm/marketplace/models/Qwen/Qwen3-8B",
        params={"cluster_id": env_id, "sequences": 8, "dtype": "float32"},
    )
    assert_golden("ray", "market", "model_detail", {"status": r.status_code, "body": r.json()})


async def test_market_host(
    golden_authed_app: FastAPI, client: AsyncClient, dbsession: AsyncSession, _fake_hub: None,
) -> None:
    env_id = await _seed_dgx_cluster(dbsession)

    class _FakeLlm:
        async def start_download(
            self, model_dao: Any, job_dao: Any, *, hf_repo_id: str, **kw: Any
        ) -> Any:
            model = await model_dao.create(
                display_name=kw.get("display_name") or hf_repo_id,
                source=ModelSource.HUGGINGFACE,
                hf_repo_id=hf_repo_id,
                hf_revision=None,
                tags=kw.get("tags"),
                status=ModelStatus.DOWNLOADING,
            )
            return model, await job_dao.create(model.id)

    golden_authed_app.dependency_overrides[get_llm_service] = lambda: _FakeLlm()
    r = await client.post(
        "/api/llm/marketplace/host",
        json={
            "repo_id": "Qwen/Qwen3-8B",
            "environment_id": env_id,
            "name": "qwen3-8b",
            "alias": "qwen3-8b",
            "copies": 1,
            "gpus_per_copy": 0.3,
            "engine_config": {
                "tool_call_parser": "hermes",
                "enable_auto_tool_choice": True,
                "max_model_len": 32768,
            },
        },
    )
    assert_golden("ray", "market", "host", {"status": r.status_code, "body": r.json()})


# ── 9. catalogue__ray_bundles (K6 T5) ─────────────────────────────────────


def test_catalogue_ray_bundles() -> None:
    catalogue = {
        bundle_id: bundle.model_dump(mode="json")
        for bundle_id, bundle in sorted(bundles._catalogue().items())  # noqa: SLF001
        if bundle.driver == "ray"
    }
    assert catalogue, "expected at least one ray bundle in _catalogue()"
    assert_golden("ray", "catalogue", "ray_bundles", catalogue)
