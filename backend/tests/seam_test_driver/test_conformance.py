"""F3 conformance suite: runs ``ray``, ``standalone`` and ``seam-test`` through one contract."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from faden_backend.db.dao.node_control_dao import NodeControlDAO
from faden_backend.db.models.inference import (
    InferenceControlPlane,
    InferenceDeployment,
    InferenceEnvironment,
    InferenceEnvironmentNode,
)
from faden_backend.db.models.llm import LLMModel, ModelSource, ModelStatus
from faden_backend.db.models.node_control import InfraNode, NodeCommandType
from faden_backend.services.inference import reconciliation
from faden_backend.services.inference.capabilities import CapabilityDocument
from faden_backend.services.inference.reconciliation import ReconciliationContext
from faden_backend.services.inference.registry import registry
from faden_backend.services.inference.service import (
    ControlPlaneService,
    DeploymentService,
    EnvironmentService,
)
from faden_backend.services.llm import monitoring
from faden_backend.services.marketplace import facts, fit
from faden_backend.services.marketplace.hardware import cluster_hardware
from tests.golden.conftest import SealingFakeNodeControl
from tests.platform_fixtures import DGX_SPARK_PLATFORM
from tests.seam_test_driver.driver import (
    DEPLOY_REFUSAL,
    FORCE_DELETE_REFUSAL,
    MEMBER_REFUSAL,
    SeamTestBareDriver,
    SeamTestDriver,
)
from tests.test_marketplace import GB10_MIB, QWEN3_8B_CONFIG
from tests.test_native_bundles import MAC

pytestmark = [pytest.mark.anyio(), pytest.mark.usefixtures("register_seam_test_drivers")]

API = "/api/inference"
API_VERSION = "inference.fadenstack.com/v1alpha1"
STEP2_XFAIL = pytest.mark.xfail(strict=True, reason="K1/K2/K4: green in step 2")

ALL_DRIVERS = ("ray", "standalone", SeamTestDriver.key)
STEP2_DRIVERS = (
    "ray",
    "standalone",
    pytest.param(SeamTestDriver.key, marks=STEP2_XFAIL),
)


def _spec(**over: Any) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "api_version": API_VERSION,
        "engine": {"name": "vllm", "config": {}},
        "scale": {"replicas": 1},
        "artifacts": {"source": "sync"},
        "service": {"path": "/v1"},
    }
    doc.update(over)
    return doc


async def _create_env(
    client: AsyncClient,
    *,
    driver: str,
    name: str,
    config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    cp = await client.post(f"{API}/control-planes", json={"name": f"cp-{name}", "driver": driver})
    assert cp.status_code == 201, cp.text
    payload: dict[str, Any] = {"control_plane_id": cp.json()["id"], "name": name}
    if config is not None:
        payload["config"] = config
    env = await client.post(f"{API}/environments", json=payload)
    assert env.status_code == 201, env.text
    return env.json()


async def _add_node(
    dbsession: AsyncSession,
    *,
    agent_id: str,
    caps: dict[str, Any],
    host: str = "10.0.0.1",
) -> InfraNode:
    node = InfraNode(agent_id=agent_id, host=host, status="healthy", capabilities_json=dict(caps))
    dbsession.add(node)
    await dbsession.flush()
    return node


async def _add_model(dbsession: AsyncSession) -> LLMModel:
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


# ── Passing today ─────────────────────────────────────────────────────────


@pytest.mark.parametrize("driver_key", ALL_DRIVERS)
async def test_registry_and_capability_document(
    driver_key: str, seam_authed_app: FastAPI, client: AsyncClient, dbsession: AsyncSession,
) -> None:
    assert registry.contains(driver_key)
    assert driver_key in registry.keys()

    resp = await client.get(f"{API}/drivers")
    assert resp.status_code == 200
    assert driver_key in resp.json()

    driver_cls = registry.get(driver_key)
    assert driver_cls is not None
    driver = driver_cls()
    env = InferenceEnvironment(
        control_plane_id=uuid.uuid4(),
        name=f"cap-{driver_key}",
    )
    doc = await driver.capabilities(env)
    assert isinstance(doc, CapabilityDocument)
    assert doc.driver == driver_key
    assert doc.missing_required() == []


@pytest.mark.parametrize("driver_key", ALL_DRIVERS)
async def test_reconcile_result_and_no_ray_post_step_for_others(
    driver_key: str, dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cp = InferenceControlPlane(name=f"rec-{driver_key}-cp", driver=driver_key)
    dbsession.add(cp)
    await dbsession.flush()

    caps = MAC if driver_key == "standalone" else DGX_SPARK_PLATFORM
    node = await _add_node(dbsession, agent_id=f"rec-{driver_key}-node", caps=caps)
    env = InferenceEnvironment(
        control_plane_id=cp.id,
        name=f"rec-{driver_key}-env",
        head_node_id=node.id,
        desired_state="running",
        config_json={"ray_tls": False} if driver_key == "ray" else {},
        observed_status_json=(
            {
                "resolved_fabric": {
                    "node_bindings": {str(node.id): {"node_id": str(node.id), "ip": node.host}},
                },
            }
            if driver_key == "ray"
            else {}
        ),
    )
    dbsession.add(env)
    await dbsession.flush()
    dbsession.add(InferenceEnvironmentNode(environment_id=env.id, node_id=node.id, role="head"))
    await dbsession.flush()

    ray_sync_calls: list[Any] = []

    class _FakeMonitoring:
        async def sync_ray_targets(self, **kwargs: Any) -> None:
            ray_sync_calls.append(kwargs)

        async def provision_environment(self, **kwargs: Any) -> None:
            pass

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
        result_json={
            "alive": True,
            "version": "2.58.0",
            "num_nodes": 1,
            "nodes": [
                {
                    "node_id": "head-1",
                    "node_ip": "10.0.0.1",
                    "state": "ALIVE",
                    "alive": True,
                    "is_head": True,
                }
            ],
            "total_gpus": 1.0,
            "available_gpus": 1.0,
            "cluster_address": "10.0.0.1:6379",
            "metrics": {"targets": [{"node_id": "head-1", "address": "10.0.0.1", "port": 40535}]},
        },
        results={
            NodeCommandType.ENSURE_RAY_RUNTIME.value: {"installed": True, "version": "2.58.0"},
            NodeCommandType.START_RAY_HEAD.value: {"started": True},
            NodeCommandType.STAGE_NATIVE_RUNTIME.value: {"staged": True, "runtime_root": "/tmp/rt"},
        },
    )

    result = await reconciliation.reconcile_environment(ctx, env)
    assert result == {
        "id": str(env.id),
        "reconciled": True,
        "reason": "dispatched to driver",
    }
    if driver_key == "ray":
        assert len(ray_sync_calls) == 1
    else:
        assert ray_sync_calls == [], f"Ray post-step must not run for {driver_key}"


@pytest.mark.parametrize("driver_key", ALL_DRIVERS)
async def test_marketplace_without_advice_matches_gpu_planner(
    driver_key: str, dbsession: AsyncSession,
) -> None:
    cp = InferenceControlPlane(name=f"mkt-{driver_key}-cp", driver=driver_key)
    dbsession.add(cp)
    await dbsession.flush()
    env = InferenceEnvironment(
        control_plane_id=cp.id,
        name=f"mkt-{driver_key}-env",
        status="ready",
        desired_state="running",
    )
    dbsession.add(env)
    await dbsession.flush()
    node = await _add_node(
        dbsession,
        agent_id=f"mkt-{driver_key}-node",
        caps=DGX_SPARK_PLATFORM if driver_key != "standalone" else {**MAC, "metal": {"unified_memory_bytes": 64 * 2**30}},
    )
    dbsession.add(InferenceEnvironmentNode(environment_id=env.id, node_id=node.id, role="head"))
    await NodeControlDAO(dbsession).upsert_inventory_snapshot(
        node_id=node.id,
        inventory_json={},
        utilization_json={
            "gpu": {
                "devices": [
                    {
                        "name": "NVIDIA GB10",
                        "memory_total_mib": GB10_MIB,
                        "memory_used_mib": 6_949,
                    }
                ]
            }
        },
    )
    await dbsession.flush()

    hw_list = await cluster_hardware(dbsession)
    hw = next(c for c in hw_list if c.environment_id == str(env.id))
    arch = facts.architecture_from_config(QWEN3_8B_CONFIG)
    needs = fit.ModelNeeds(
        weights_bytes=16_381_470_720,
        kv_bytes_per_token=arch.kv_bytes_per_token(),
        max_context=40960,
        attention_heads=32,
    )
    actual_plan = fit.plan(needs, hw)

    if driver_key == "standalone":
        assert hw.metal is not None
        assert actual_plan.status == "fits"
    else:
        assert hw.metal is None
        gpu_only = fit.ClusterHardware(
            environment_id=hw.environment_id,
            name=hw.name,
            status=hw.status,
            machines=hw.machines,
            vllm_version=hw.vllm_version,
            runtime=hw.runtime,
            metal=None,
        )
        assert actual_plan.to_dict() == fit.plan(needs, gpu_only).to_dict()


async def test_bare_driver_gets_no_manager_answers(dbsession: AsyncSession) -> None:
    cp = InferenceControlPlane(name="bare-cp", driver=SeamTestBareDriver.key)
    dbsession.add(cp)
    await dbsession.flush()
    env = InferenceEnvironment(control_plane_id=cp.id, name="bare-env", desired_state="running")
    dbsession.add(env)
    await dbsession.flush()
    model = await _add_model(dbsession)
    dep = InferenceDeployment(
        environment_id=env.id,
        model_id=model.id,
        name="bare-dep",
        spec_json=_spec(),
    )
    dbsession.add(dep)
    await dbsession.flush()

    ctx = ReconciliationContext(
        session=dbsession,
        control_planes=ControlPlaneService(dbsession),
        environments=EnvironmentService(dbsession),
        deployments=DeploymentService(dbsession),
    )
    env_res = await reconciliation.reconcile_environment(ctx, env)
    assert env_res == {
        "id": str(env.id),
        "reconciled": False,
        "reason": "driver exposes no environment manager",
    }
    dep_res = await reconciliation.reconcile_deployment(ctx, dep)
    assert dep_res == {
        "id": str(dep.id),
        "reconciled": False,
        "reason": "driver exposes no deployment manager",
    }


# ── K1 / K2 / K4: green for ray & standalone today, strict xfail for seam-test until step 2 ──


@pytest.mark.parametrize("driver_key", STEP2_DRIVERS)
async def test_add_node_admission(
    driver_key: str, seam_authed_app: FastAPI, client: AsyncClient, dbsession: AsyncSession,
) -> None:
    env = await _create_env(client, driver=driver_key, name=f"admit-node-{driver_key}")
    bad_node = await _add_node(
        dbsession,
        agent_id=f"bad-node-{driver_key}",
        caps={"machine": "x86_64"},
    )
    r = await client.post(
        f"{API}/environments/{env['id']}/nodes",
        json={"node_id": str(bad_node.id), "role": "head"},
    )
    assert r.status_code == 409, r.text
    if driver_key == SeamTestDriver.key:
        assert r.json()["detail"] == MEMBER_REFUSAL


@pytest.mark.parametrize("driver_key", STEP2_DRIVERS)
async def test_deploy_admission(
    driver_key: str, seam_authed_app: FastAPI, client: AsyncClient, dbsession: AsyncSession,
) -> None:
    env = await _create_env(
        client,
        driver=driver_key,
        name=f"admit-dep-{driver_key}",
        config={"ray_tls": False} if driver_key == "ray" else None,
    )
    model = await _add_model(dbsession)
    if driver_key == "ray":
        r = await client.post(
            f"{API}/deployments",
            json={
                "environment_id": env["id"],
                "model_id": str(model.id),
                "name": "dep-ray",
                "spec": _spec(),
            },
        )
        assert r.status_code == 201, r.text
    elif driver_key == "standalone":
        mac = await _add_node(dbsession, agent_id="admit-mac", caps=MAC)
        assert (
            await client.post(
                f"{API}/environments/{env['id']}/nodes",
                json={"node_id": str(mac.id), "role": "head"},
            )
        ).status_code == 201
        r = await client.post(
            f"{API}/deployments",
            json={
                "environment_id": env["id"],
                "model_id": str(model.id),
                "name": "dep-mac",
                "spec": _spec(scale={"replicas": 2}),
            },
        )
        assert r.status_code == 409
    else:
        r = await client.post(
            f"{API}/deployments",
            json={
                "environment_id": env["id"],
                "model_id": str(model.id),
                "name": "dep-seam",
                "spec": _spec(scale={"replicas": 2}),
            },
        )
        assert r.status_code == 409
        assert r.json()["detail"] == DEPLOY_REFUSAL


@pytest.mark.parametrize("driver_key", STEP2_DRIVERS)
async def test_force_delete(
    driver_key: str, seam_authed_app: FastAPI, client: AsyncClient, dbsession: AsyncSession,
) -> None:
    env = await _create_env(
        client,
        driver=driver_key,
        name=f"force-{driver_key}",
        config={"ray_tls": False} if driver_key == "ray" else None,
    )
    if driver_key == "standalone":
        mac = await _add_node(
            dbsession,
            agent_id="force-mac",
            caps={**MAC, "metal": {"unified_memory_bytes": 64 * 2**30}},
        )
        assert (
            await client.post(
                f"{API}/environments/{env['id']}/nodes",
                json={"node_id": str(mac.id), "role": "head"},
            )
        ).status_code == 201
    model = await _add_model(dbsession)
    created = await client.post(
        f"{API}/deployments",
        json={
            "environment_id": env["id"],
            "model_id": str(model.id),
            "name": f"force-dep-{driver_key}",
            "spec": _spec(),
        },
    )
    assert created.status_code == 201, created.text
    dep_id = created.json()["id"]

    if driver_key == "standalone":
        assert (await client.delete(f"{API}/deployments/{dep_id}")).status_code == 204
        row = await dbsession.get(InferenceDeployment, uuid.UUID(dep_id))
        assert row is not None
        row.observed_status_json = {"native": {"deleting_since": datetime.now(tz=UTC).isoformat()}}
        await dbsession.flush()

    r = await client.delete(f"{API}/deployments/{dep_id}", params={"force": "true"})
    assert r.status_code == 409
    if driver_key == SeamTestDriver.key:
        assert r.json()["detail"] == FORCE_DELETE_REFUSAL


@pytest.mark.parametrize("driver_key", STEP2_DRIVERS)
async def test_planner_sentence_names_driver_label(
    driver_key: str, seam_authed_app: FastAPI, client: AsyncClient, dbsession: AsyncSession,
) -> None:
    env = await _create_env(
        client,
        driver=driver_key,
        name=f"plan-{driver_key}",
        config={"ray_tls": False} if driver_key == "ray" else None,
    )
    # A platform with no certified bundle for any driver triggers the planner's refusal text.
    node = await _add_node(
        dbsession,
        agent_id=f"plan-node-{driver_key}",
        caps={"os": "Linux", "machine": "riscv64"},
    )
    # Insert membership directly so add_node admission doesn't block this planner-text check.
    dbsession.add(
        InferenceEnvironmentNode(
            environment_id=uuid.UUID(env["id"]),
            node_id=node.id,
            role="head",
        )
    )
    await dbsession.flush()

    r = await client.post(f"{API}/environments/{env['id']}/plan", params={"validate": "false"})
    assert r.status_code == 200, r.text
    node_text = r.json()["runtime"]["node_results"][str(node.id)]
    if driver_key == "ray":
        assert "Ray" in node_text
    elif driver_key == "standalone":
        assert "standalone" in node_text or "Mac" in node_text
    else:
        assert SeamTestDriver.label in node_text
