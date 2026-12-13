"""G2 characterization (golden) tests for the Mac (``standalone``) driver.

Every expected JSON file in ``mac/`` was recorded from the unchanged base commit.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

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
from faden_backend.services.inference import reconciliation
from faden_backend.services.inference.drivers.standalone import commands as standalone_commands
from faden_backend.services.inference.reconciliation import ReconciliationContext
from faden_backend.services.inference.service import (
    ControlPlaneService,
    DeploymentService,
    EnvironmentService,
)
from faden_backend.services.llm import monitoring
from faden_backend.services.llm.monitoring import MonitoringProvisioner
from tests.golden.conftest import SealingFakeNodeControl, assert_golden
from tests.test_native_bundles import MAC

pytestmark = pytest.mark.anyio()

API = "/api/inference"
API_VERSION = "inference.fadenstack.com/v1alpha1"
MAC_64G = {**MAC, "metal": {"unified_memory_bytes": 64 * 2**30, "recommended_max_working_set_bytes": 40 * 2**30}}

_FIXED_CP_ID = uuid.UUID("11111111-1111-4111-8111-000000000001")
_FIXED_ENV_ID = uuid.UUID("11111111-1111-4111-8111-000000000002")
_FIXED_NODE_ID = uuid.UUID("11111111-1111-4111-8111-000000000003")
_FIXED_MODEL_ID = uuid.UUID("11111111-1111-4111-8111-000000000004")
_FIXED_DEP_ID = uuid.UUID("11111111-1111-4111-8111-000000000005")
_FIXED_ASK_UUID = uuid.UUID("22222222-2222-4222-8222-222222222222")


async def _add_node(
    dbsession: AsyncSession,
    *,
    agent_id: str,
    caps: dict[str, Any],
    host: str = "10.0.0.9",
    status: str = "healthy",
) -> InfraNode:
    node = InfraNode(
        agent_id=agent_id,
        host=host,
        status=status,
        capabilities_json=dict(caps),
    )
    dbsession.add(node)
    await dbsession.flush()
    return node


# ── create_standalone (step 2 moves this code) ────────────────────────────


async def test_api_standalone_create(
    golden_authed_app: FastAPI, client: AsyncClient, dbsession: AsyncSession,
) -> None:
    mac = await _add_node(dbsession, agent_id="mac-studio-01", caps=MAC)
    r = await client.post(
        f"{API}/environments/standalone",
        json={"node_id": str(mac.id), "name": "studio-mac"},
    )
    body = r.json()
    plane_resp = await client.get(f"{API}/control-planes/{body['control_plane_id']}")
    assert_golden(
        "mac",
        "api",
        "standalone_create",
        {
            "status": r.status_code,
            "body": body,
            "control_plane_status": plane_resp.status_code,
            "control_plane": plane_resp.json(),
        },
    )


async def test_api_standalone_again(
    golden_authed_app: FastAPI, client: AsyncClient, dbsession: AsyncSession,
) -> None:
    mac = await _add_node(dbsession, agent_id="mac-studio-02", caps=MAC)
    first = await client.post(
        f"{API}/environments/standalone",
        json={"node_id": str(mac.id), "name": "studio-first"},
    )
    assert first.status_code == 201
    second = await client.post(
        f"{API}/environments/standalone",
        json={"node_id": str(mac.id), "name": "studio-other-name"},
    )
    assert second.json()["id"] == first.json()["id"]
    assert_golden(
        "mac",
        "api",
        "standalone_again",
        {
            "first_status": first.status_code,
            "second_status": second.status_code,
            "same_id": second.json()["id"] == first.json()["id"],
            "body": second.json(),
        },
    )


async def test_api_standalone_member_elsewhere(
    golden_authed_app: FastAPI, client: AsyncClient, dbsession: AsyncSession,
) -> None:
    cp = await client.post(f"{API}/control-planes", json={"name": "ray-cp", "driver": "ray"})
    assert cp.status_code == 201
    env = await client.post(
        f"{API}/environments",
        json={
            "control_plane_id": cp.json()["id"],
            "name": "existing-ray-cluster",
            "config": {"ray_tls": False},
        },
    )
    assert env.status_code == 201
    mac = await _add_node(dbsession, agent_id="mac-member-elsewhere", caps=MAC)
    added = await client.post(
        f"{API}/environments/{env.json()['id']}/nodes",
        json={"node_id": str(mac.id), "role": "worker"},
    )
    assert added.status_code == 201
    r = await client.post(
        f"{API}/environments/standalone",
        json={"node_id": str(mac.id)},
    )
    assert_golden(
        "mac",
        "api",
        "standalone_member_elsewhere",
        {"status": r.status_code, "body": r.json()},
    )


async def test_api_standalone_refused(
    golden_authed_app: FastAPI, client: AsyncClient, dbsession: AsyncSession,
) -> None:
    old_mac = await _add_node(
        dbsession,
        agent_id="mac-old-agent",
        caps={k: v for k, v in MAC.items() if k != "native_runtime"},
    )
    r = await client.post(
        f"{API}/environments/standalone",
        json={"node_id": str(old_mac.id)},
    )
    assert_golden(
        "mac",
        "api",
        "standalone_refused",
        {"status": r.status_code, "body": r.json()},
    )


async def test_api_standalone_own_env_refused(
    golden_authed_app: FastAPI, client: AsyncClient, dbsession: AsyncSession,
) -> None:
    mac = await _add_node(dbsession, agent_id="mac-downgraded", caps=MAC)
    first = await client.post(
        f"{API}/environments/standalone",
        json={"node_id": str(mac.id), "name": "studio-downgraded"},
    )
    assert first.status_code == 201
    # Downgrade the agent afterwards: the existing standalone environment is still returned before judging.
    mac.capabilities_json = {k: v for k, v in MAC.items() if k != "native_runtime"}
    await dbsession.flush()
    second = await client.post(
        f"{API}/environments/standalone",
        json={"node_id": str(mac.id), "name": "ignored-name"},
    )
    assert_golden(
        "mac",
        "api",
        "standalone_own_env_refused",
        {
            "status": second.status_code,
            "same_id": second.json()["id"] == first.json()["id"],
            "body": second.json(),
        },
    )


async def test_api_standalone_unknown_node(
    golden_authed_app: FastAPI, client: AsyncClient,
) -> None:
    r = await client.post(
        f"{API}/environments/standalone",
        json={"node_id": str(uuid.uuid4())},
    )
    assert_golden(
        "mac",
        "api",
        "standalone_unknown_node",
        {"status": r.status_code, "body": r.json()},
    )


# ── Helpers for the rest of G2 ────────────────────────────────────────────


def _mac_spec(**over: Any) -> dict[str, Any]:
    spec: dict[str, Any] = {
        "api_version": API_VERSION,
        "engine": {"name": "vllm", "config": {}},
        "scale": {"replicas": 1},
        "artifacts": {
            "source": "local_path",
            "root_path": "/var/db/fadenstack/agent/models/qwen3-0.6b",
        },
        "service": {"path": "/v1"},
    }
    spec.update(over)
    return spec


async def _create_standalone_env(
    client: AsyncClient, *, name: str = "mac-env"
) -> dict[str, Any]:
    cp = await client.post(f"{API}/control-planes", json={"name": f"cp-{name}", "driver": "standalone"})
    assert cp.status_code == 201, cp.text
    env = await client.post(
        f"{API}/environments",
        json={"control_plane_id": cp.json()["id"], "name": name},
    )
    assert env.status_code == 201, env.text
    return env.json()


async def _create_model(dbsession: AsyncSession) -> LLMModel:
    model = LLMModel(
        display_name="Qwen/Qwen3-0.6B",
        source=ModelSource.HUGGINGFACE,
        status=ModelStatus.AVAILABLE,
        hf_repo_id="Qwen/Qwen3-0.6B",
        hf_revision="main",
    )
    dbsession.add(model)
    await dbsession.flush()
    return model


# ── GET /api/inference/drivers ────────────────────────────────────────────


async def test_api_drivers(golden_authed_app: FastAPI, client: AsyncClient) -> None:
    r = await client.get(f"{API}/drivers")
    assert_golden("mac", "api", "drivers", {"status": r.status_code, "body": r.json()})


# ── Add-node and deploy refusals ──────────────────────────────────────────


async def test_api_add_node_refused_agent(
    golden_authed_app: FastAPI, client: AsyncClient, dbsession: AsyncSession,
) -> None:
    env = await _create_standalone_env(client, name="mac-add-refused")
    old = await _add_node(
        dbsession,
        agent_id="mac-no-native",
        caps={k: v for k, v in MAC.items() if k != "native_runtime"},
    )
    r = await client.post(
        f"{API}/environments/{env['id']}/nodes",
        json={"node_id": str(old.id), "role": "head"},
    )
    assert_golden("mac", "api", "add_node_refused_agent", {"status": r.status_code, "body": r.json()})


async def test_api_add_node_second_machine(
    golden_authed_app: FastAPI, client: AsyncClient, dbsession: AsyncSession,
) -> None:
    env = await _create_standalone_env(client, name="mac-add-second")
    first = await _add_node(dbsession, agent_id="mac-first", caps=MAC, host="10.0.0.9")
    second = await _add_node(dbsession, agent_id="mac-second", caps=MAC, host="10.0.0.10")
    ok = await client.post(
        f"{API}/environments/{env['id']}/nodes",
        json={"node_id": str(first.id), "role": "head"},
    )
    assert ok.status_code == 201
    r = await client.post(
        f"{API}/environments/{env['id']}/nodes",
        json={"node_id": str(second.id), "role": "worker"},
    )
    assert_golden(
        "mac", "api", "add_node_second_machine", {"status": r.status_code, "body": r.json()}
    )


async def test_api_deploy_refused_no_machine(
    golden_authed_app: FastAPI, client: AsyncClient, dbsession: AsyncSession,
) -> None:
    env = await _create_standalone_env(client, name="mac-empty")
    model = await _create_model(dbsession)
    r = await client.post(
        f"{API}/deployments",
        json={"environment_id": env["id"], "model_id": str(model.id), "name": "d1", "spec": _mac_spec()},
    )
    assert_golden(
        "mac", "api", "deploy_refused_no_machine", {"status": r.status_code, "body": r.json()}
    )


async def _env_with_mac(
    client: AsyncClient, dbsession: AsyncSession, *, name: str, caps: dict[str, Any] = MAC_64G
) -> tuple[dict[str, Any], InfraNode, LLMModel]:
    env = await _create_standalone_env(client, name=name)
    mac = await _add_node(dbsession, agent_id=f"node-{name}", caps=caps)
    added = await client.post(
        f"{API}/environments/{env['id']}/nodes",
        json={"node_id": str(mac.id), "role": "head"},
    )
    assert added.status_code == 201, added.text
    model = await _create_model(dbsession)
    return env, mac, model


async def test_api_deploy_refused_replicas_2(
    golden_authed_app: FastAPI, client: AsyncClient, dbsession: AsyncSession,
) -> None:
    env, _mac, model = await _env_with_mac(client, dbsession, name="mac-rep2")
    r = await client.post(
        f"{API}/deployments",
        json={
            "environment_id": env["id"],
            "model_id": str(model.id),
            "name": "d-rep2",
            "spec": _mac_spec(scale={"replicas": 2}),
        },
    )
    assert_golden(
        "mac", "api", "deploy_refused_replicas_2", {"status": r.status_code, "body": r.json()}
    )


async def test_api_deploy_refused_autoscale(
    golden_authed_app: FastAPI, client: AsyncClient, dbsession: AsyncSession,
) -> None:
    env, _mac, model = await _env_with_mac(client, dbsession, name="mac-auto")
    r = await client.post(
        f"{API}/deployments",
        json={
            "environment_id": env["id"],
            "model_id": str(model.id),
            "name": "d-auto",
            "spec": _mac_spec(scale={"autoscale": {"min_replicas": 1, "max_replicas": 2}}),
        },
    )
    assert_golden(
        "mac", "api", "deploy_refused_autoscale", {"status": r.status_code, "body": r.json()}
    )


async def test_api_deploy_refused_engine_setting(
    golden_authed_app: FastAPI, client: AsyncClient, dbsession: AsyncSession,
) -> None:
    env, _mac, model = await _env_with_mac(client, dbsession, name="mac-eng")
    r = await client.post(
        f"{API}/deployments",
        json={
            "environment_id": env["id"],
            "model_id": str(model.id),
            "name": "d-eng",
            "spec": _mac_spec(engine={"name": "vllm", "config": {"kv_cache_dtype": "fp8"}}),
        },
    )
    assert_golden(
        "mac", "api", "deploy_refused_engine_setting", {"status": r.status_code, "body": r.json()}
    )


async def test_api_deploy_refused_memory(
    golden_authed_app: FastAPI, client: AsyncClient, dbsession: AsyncSession,
) -> None:
    env, _mac, model = await _env_with_mac(client, dbsession, name="mac-mem")
    r = await client.post(
        f"{API}/deployments",
        json={
            "environment_id": env["id"],
            "model_id": str(model.id),
            "name": "d-mem",
            "spec": _mac_spec(resources={"replica": {"memory": "64Gi"}}),
        },
    )
    assert_golden(
        "mac", "api", "deploy_refused_memory", {"status": r.status_code, "body": r.json()}
    )


async def test_api_deploy_refused_extension_args(
    golden_authed_app: FastAPI, client: AsyncClient, dbsession: AsyncSession,
) -> None:
    env, _mac, model = await _env_with_mac(client, dbsession, name="mac-ext")
    r = await client.post(
        f"{API}/deployments",
        json={
            "environment_id": env["id"],
            "model_id": str(model.id),
            "name": "d-ext",
            "spec": _mac_spec(extensions={"standalone": {"extra_args": ["--trust-remote-code"]}}),
        },
    )
    assert_golden(
        "mac", "api", "deploy_refused_extension_args", {"status": r.status_code, "body": r.json()}
    )


async def test_api_deploy_refused_one_model(
    golden_authed_app: FastAPI, client: AsyncClient, dbsession: AsyncSession,
) -> None:
    env, _mac, model = await _env_with_mac(client, dbsession, name="mac-one")
    first = await client.post(
        f"{API}/deployments",
        json={"environment_id": env["id"], "model_id": str(model.id), "name": "d-one", "spec": _mac_spec()},
    )
    assert first.status_code == 201, first.text
    second = await client.post(
        f"{API}/deployments",
        json={"environment_id": env["id"], "model_id": str(model.id), "name": "d-two", "spec": _mac_spec()},
    )
    assert_golden(
        "mac", "api", "deploy_refused_one_model", {"status": second.status_code, "body": second.json()}
    )


# ── order__* (Mac) ────────────────────────────────────────────────────────


async def test_order_no_machine_and_replicas_2(
    golden_authed_app: FastAPI, client: AsyncClient, dbsession: AsyncSession,
) -> None:
    env = await _create_standalone_env(client, name="mac-ord-nomac")
    model = await _create_model(dbsession)
    r = await client.post(
        f"{API}/deployments",
        json={
            "environment_id": env["id"],
            "model_id": str(model.id),
            "name": "d-ord-nomac",
            "spec": _mac_spec(scale={"replicas": 2}),
        },
    )
    assert_golden(
        "mac", "order", "no_machine_and_replicas_2", {"status": r.status_code, "body": r.json()}
    )


async def test_order_refused_machine_and_replicas_2(
    golden_authed_app: FastAPI, client: AsyncClient, dbsession: AsyncSession,
) -> None:
    env, mac, model = await _env_with_mac(client, dbsession, name="mac-ord-refmac")
    # Downgrade the machine after joining so node_refusal fires on deploy alongside replicas=2.
    mac.capabilities_json = {k: v for k, v in MAC.items() if k != "model_tls_native"}
    await dbsession.flush()
    r = await client.post(
        f"{API}/deployments",
        json={
            "environment_id": env["id"],
            "model_id": str(model.id),
            "name": "d-ord-refmac",
            "spec": _mac_spec(scale={"replicas": 2}),
        },
    )
    assert_golden(
        "mac",
        "order",
        "refused_machine_and_replicas_2",
        {"status": r.status_code, "body": r.json()},
    )


async def test_order_replicas_2_and_engine_setting(
    golden_authed_app: FastAPI, client: AsyncClient, dbsession: AsyncSession,
) -> None:
    env, _mac, model = await _env_with_mac(client, dbsession, name="mac-ord-repeng")
    r = await client.post(
        f"{API}/deployments",
        json={
            "environment_id": env["id"],
            "model_id": str(model.id),
            "name": "d-ord-repeng",
            "spec": _mac_spec(
                scale={"replicas": 2},
                engine={"name": "vllm", "config": {"kv_cache_dtype": "fp8"}},
            ),
        },
    )
    assert_golden(
        "mac",
        "order",
        "replicas_2_and_engine_setting",
        {"status": r.status_code, "body": r.json()},
    )


async def test_order_engine_setting_and_memory(
    golden_authed_app: FastAPI, client: AsyncClient, dbsession: AsyncSession,
) -> None:
    env, _mac, model = await _env_with_mac(client, dbsession, name="mac-ord-engmem")
    r = await client.post(
        f"{API}/deployments",
        json={
            "environment_id": env["id"],
            "model_id": str(model.id),
            "name": "d-ord-engmem",
            "spec": _mac_spec(
                engine={"name": "vllm", "config": {"kv_cache_dtype": "fp8"}},
                resources={"replica": {"memory": "64Gi"}},
            ),
        },
    )
    assert_golden(
        "mac",
        "order",
        "engine_setting_and_memory",
        {"status": r.status_code, "body": r.json()},
    )


async def test_order_second_machine_also_refused(
    golden_authed_app: FastAPI, client: AsyncClient, dbsession: AsyncSession,
) -> None:
    env, _mac, _model = await _env_with_mac(client, dbsession, name="mac-ord-second")
    bad_second = await _add_node(
        dbsession,
        agent_id="mac-second-bad",
        host="10.0.0.11",
        caps={k: v for k, v in MAC.items() if k != "native_runtime"},
    )
    r = await client.post(
        f"{API}/environments/{env['id']}/nodes",
        json={"node_id": str(bad_second.id), "role": "worker"},
    )
    assert_golden(
        "mac",
        "order",
        "second_machine_also_refused",
        {"status": r.status_code, "body": r.json()},
    )


async def test_order_patch_to_replicas_2(
    golden_authed_app: FastAPI, client: AsyncClient, dbsession: AsyncSession,
) -> None:
    env, _mac, model = await _env_with_mac(client, dbsession, name="mac-ord-patch")
    created = await client.post(
        f"{API}/deployments",
        json={"environment_id": env["id"], "model_id": str(model.id), "name": "d-patch", "spec": _mac_spec()},
    )
    assert created.status_code == 201, created.text
    dep_id = created.json()["id"]
    r = await client.patch(
        f"{API}/deployments/{dep_id}",
        json={"spec": _mac_spec(scale={"replicas": 2})},
    )
    assert_golden(
        "mac", "order", "patch_to_replicas_2", {"status": r.status_code, "body": r.json()}
    )


# ── Force delete (Mac) ────────────────────────────────────────────────────


async def test_api_force_waiting(
    golden_authed_app: FastAPI, client: AsyncClient, dbsession: AsyncSession,
) -> None:
    env, _mac, model = await _env_with_mac(client, dbsession, name="mac-force-wait")
    created = await client.post(
        f"{API}/deployments",
        json={"environment_id": env["id"], "model_id": str(model.id), "name": "d-fwait", "spec": _mac_spec()},
    )
    assert created.status_code == 201
    dep_id = created.json()["id"]
    soft = await client.delete(f"{API}/deployments/{dep_id}")
    assert soft.status_code == 204
    dep_row = await dbsession.get(InferenceDeployment, uuid.UUID(dep_id))
    assert dep_row is not None
    # A little ahead, so a slow run still answers "0 s of 300 s".
    since = datetime.now(tz=UTC) + timedelta(seconds=0.9)
    dep_row.observed_status_json = {"native": {"deleting_since": since.isoformat()}}
    await dbsession.flush()
    r = await client.delete(f"{API}/deployments/{dep_id}", params={"force": "true"})
    assert_golden("mac", "api", "force_waiting", {"status": r.status_code, "body": r.json()})


async def test_api_force_offline(
    golden_authed_app: FastAPI, client: AsyncClient, dbsession: AsyncSession,
) -> None:
    env, mac, model = await _env_with_mac(client, dbsession, name="mac-force-off")
    created = await client.post(
        f"{API}/deployments",
        json={"environment_id": env["id"], "model_id": str(model.id), "name": "d-foff", "spec": _mac_spec()},
    )
    assert created.status_code == 201
    dep_id = created.json()["id"]
    soft = await client.delete(f"{API}/deployments/{dep_id}")
    assert soft.status_code == 204
    mac.status = "offline"
    await dbsession.flush()
    r = await client.delete(f"{API}/deployments/{dep_id}", params={"force": "true"})
    dep_row = await dbsession.get(InferenceDeployment, uuid.UUID(dep_id))
    assert dep_row is not None
    assert_golden(
        "mac",
        "api",
        "force_offline",
        {
            "status": r.status_code,
            "force_delete_flag": ((dep_row.observed_status_json or {}).get("native") or {}).get(
                "force_delete"
            ),
        },
    )


# ── Payloads, idempotency keys, and reconcile results ─────────────────────


async def _seed_fixed_mac_stack(
    dbsession: AsyncSession, *, env_status: str = EnvironmentStatus.PENDING.value
) -> tuple[InferenceEnvironment, InfraNode, InferenceDeployment]:
    cp = InferenceControlPlane(id=_FIXED_CP_ID, name="mac-fixed-cp", driver="standalone")
    dbsession.add(cp)
    await dbsession.flush()
    node = InfraNode(
        id=_FIXED_NODE_ID,
        agent_id="mac-fixed-01",
        host="10.0.0.9",
        status="healthy",
        capabilities_json=dict(MAC_64G),
    )
    dbsession.add(node)
    await dbsession.flush()
    env = InferenceEnvironment(
        id=_FIXED_ENV_ID,
        control_plane_id=cp.id,
        name="mac-fixed-env",
        desired_state="running",
        status=env_status,
    )
    dbsession.add(env)
    await dbsession.flush()
    dbsession.add(InferenceEnvironmentNode(environment_id=env.id, node_id=node.id, role="head"))
    model = LLMModel(
        id=_FIXED_MODEL_ID,
        display_name="Qwen/Qwen3-0.6B",
        source=ModelSource.HUGGINGFACE,
        status=ModelStatus.AVAILABLE,
        hf_repo_id="Qwen/Qwen3-0.6B",
        hf_revision="main",
    )
    dbsession.add(model)
    await dbsession.flush()
    dep = InferenceDeployment(
        id=_FIXED_DEP_ID,
        environment_id=env.id,
        model_id=model.id,
        name="mac-fixed-dep",
        spec_json=_mac_spec(),
    )
    dbsession.add(dep)
    await dbsession.flush()
    return env, node, dep


def _cmd_record(cmd: Any) -> dict[str, Any]:
    return {
        "command_type": cmd.command_type,
        "idempotency_key": cmd.idempotency_key,
        "payload": cmd.payload_json,
    }


async def test_command_stage_and_env_reconcile(
    dbsession: AsyncSession,
) -> None:
    env, _node, _dep = await _seed_fixed_mac_stack(dbsession)
    ctx = ReconciliationContext(
        session=dbsession,
        control_planes=ControlPlaneService(dbsession),
        environments=EnvironmentService(dbsession),
        deployments=DeploymentService(dbsession),
    )
    fake = SealingFakeNodeControl(
        dbsession,
        results={
            NodeCommandType.STAGE_NATIVE_RUNTIME.value: {
                "staged": True,
                "runtime_root": "/var/db/fadenstack/runtimes/vllm0.34.0",
            },
        },
    )
    ctx._node_control = fake  # noqa: SLF001
    reconcile_result = await reconciliation.reconcile_environment(ctx, env)
    assert_golden(
        "mac",
        "command",
        "stage_and_reconcile",
        {
            "reconcile_result": reconcile_result,
            "env_status": str(getattr(env.status, "value", env.status)),
            "commands": [_cmd_record(c) for c in fake.issued],
        },
    )


async def test_command_start_status_route_and_dep_reconcile(
    dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Deterministic UUID at the randomness boundary for NativeCommands.ask (:126).
    monkeypatch.setattr(standalone_commands.uuid, "uuid4", lambda: _FIXED_ASK_UUID)
    env, _node, dep = await _seed_fixed_mac_stack(dbsession, env_status=EnvironmentStatus.READY.value)
    ctx = ReconciliationContext(
        session=dbsession,
        control_planes=ControlPlaneService(dbsession),
        environments=EnvironmentService(dbsession),
        deployments=DeploymentService(dbsession),
    )
    fake = SealingFakeNodeControl(
        dbsession,
        results={
            NodeCommandType.START_NATIVE_WORKER.value: {"pid": 4242, "port": 28100},
            NodeCommandType.NATIVE_WORKER_STATUS.value: {"state": "ready", "port": 28100},
            NodeCommandType.MODEL_TLS_ROUTE.value: {"protected": True},
        },
    )
    ctx._node_control = fake  # noqa: SLF001
    reconcile_result = await reconciliation.reconcile_deployment(ctx, dep)
    assert_golden(
        "mac",
        "command",
        "start_status_route_and_reconcile",
        {
            "reconcile_result": reconcile_result,
            "phase": dep.phase,
            "phase_message": dep.phase_message,
            "commands": [_cmd_record(c) for c in fake.issued],
        },
    )


async def test_command_start_with_extension(
    dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The spec extension reaches the engine: its extra arguments and its environment."""
    monkeypatch.setattr(standalone_commands.uuid, "uuid4", lambda: _FIXED_ASK_UUID)
    _env, _node, dep = await _seed_fixed_mac_stack(dbsession, env_status=EnvironmentStatus.READY.value)
    dep.spec_json = _mac_spec(
        extensions={"standalone": {"extra_args": ["--seed", "7"], "env": {"VLLM_LOGGING_LEVEL": "WARNING"}}}
    )
    await dbsession.flush()
    ctx = ReconciliationContext(
        session=dbsession,
        control_planes=ControlPlaneService(dbsession),
        environments=EnvironmentService(dbsession),
        deployments=DeploymentService(dbsession),
    )
    fake = SealingFakeNodeControl(
        dbsession,
        results={NodeCommandType.START_NATIVE_WORKER.value: {"pid": 4242, "port": 28100}},
    )
    ctx._node_control = fake  # noqa: SLF001
    await reconciliation.reconcile_deployment(ctx, dep)
    assert_golden(
        "mac",
        "command",
        "start_with_extension",
        {"commands": [_cmd_record(c) for c in fake.by_type(NodeCommandType.START_NATIVE_WORKER.value)]},
    )


async def test_reconcile_refuses_extension_args(dbsession: AsyncSession) -> None:
    """The reconciler asks again, for a spec that did not come through today's deploy check."""
    _env, _node, dep = await _seed_fixed_mac_stack(dbsession, env_status=EnvironmentStatus.READY.value)
    dep.spec_json = _mac_spec(extensions={"standalone": {"extra_args": ["--trust-remote-code"]}})
    await dbsession.flush()
    ctx = ReconciliationContext(
        session=dbsession,
        control_planes=ControlPlaneService(dbsession),
        environments=EnvironmentService(dbsession),
        deployments=DeploymentService(dbsession),
    )
    fake = SealingFakeNodeControl(dbsession)
    ctx._node_control = fake  # noqa: SLF001
    await reconciliation.reconcile_deployment(ctx, dep)
    assert_golden(
        "mac",
        "reconcile",
        "refused_extension_args",
        {"phase": dep.phase, "phase_message": dep.phase_message, "commands": [_cmd_record(c) for c in fake.issued]},
    )


async def test_reconcile_metrics_target_follows_the_deployment(
    dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """One pass starts the engine AND registers its metrics target: the target step runs after the manager."""
    monkeypatch.setattr(standalone_commands.uuid, "uuid4", lambda: _FIXED_ASK_UUID)
    targets_file = tmp_path / "targets.json"
    targets_file.write_text("[]", encoding="utf-8")
    prov = MonitoringProvisioner(targets_file=str(targets_file))
    monkeypatch.setattr(monitoring, "get_monitoring_provisioner", lambda: prov)

    async def no_dashboard(**_: Any) -> None:
        return None

    monkeypatch.setattr(prov, "provision_environment", no_dashboard)
    monkeypatch.setattr(prov, "_schedule_reload", lambda: None)

    env, node, dep = await _seed_fixed_mac_stack(dbsession, env_status=EnvironmentStatus.READY.value)
    node.capabilities_json = {**MAC_64G, "native_metrics": {"port": 9468}}
    await dbsession.flush()
    ctx = ReconciliationContext(
        session=dbsession,
        control_planes=ControlPlaneService(dbsession),
        environments=EnvironmentService(dbsession),
        deployments=DeploymentService(dbsession),
    )
    ctx._node_control = SealingFakeNodeControl(  # noqa: SLF001
        dbsession,
        results={
            NodeCommandType.STAGE_NATIVE_RUNTIME.value: {
                "staged": True,
                "runtime_root": "/var/db/fadenstack/runtimes/vllm0.34.0",
            },
            NodeCommandType.START_NATIVE_WORKER.value: {"pid": 4242, "port": 28100},
            NodeCommandType.NATIVE_WORKER_STATUS.value: {"state": "ready", "port": 28100},
            NodeCommandType.MODEL_TLS_ROUTE.value: {"protected": True},
            NodeCommandType.STOP_NATIVE_WORKER.value: {"stopped": True},
        },
    )

    def targets() -> Any:
        return json.loads(targets_file.read_text(encoding="utf-8"))

    recorded: dict[str, Any] = {"before": {"phase": dep.phase, "targets": targets()}}
    await reconciliation.reconcile_deployment(ctx, dep)
    recorded["deployment_pass"] = {"phase": dep.phase, "targets": targets()}

    targets_file.write_text("[]", encoding="utf-8")
    await reconciliation.reconcile_environment(ctx, env)
    recorded["environment_pass"] = {"phase": dep.phase, "targets": targets()}

    dep.desired_state = DeploymentDesiredState.STOPPED.value
    dep.generation += 1
    await reconciliation.reconcile_deployment(ctx, dep)
    recorded["after_stop"] = {"phase": dep.phase, "targets": targets()}
    assert_golden("mac", "reconcile", "metrics_target", recorded)


async def test_command_unroute_and_stop(
    dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(standalone_commands.uuid, "uuid4", lambda: _FIXED_ASK_UUID)
    env, _node, dep = await _seed_fixed_mac_stack(dbsession, env_status=EnvironmentStatus.READY.value)
    ctx = ReconciliationContext(
        session=dbsession,
        control_planes=ControlPlaneService(dbsession),
        environments=EnvironmentService(dbsession),
        deployments=DeploymentService(dbsession),
    )
    fake = SealingFakeNodeControl(
        dbsession,
        results={
            NodeCommandType.START_NATIVE_WORKER.value: {"pid": 4242, "port": 28100},
            NodeCommandType.NATIVE_WORKER_STATUS.value: {"state": "ready", "port": 28100},
            NodeCommandType.MODEL_TLS_ROUTE.value: {"protected": True},
            NodeCommandType.STOP_NATIVE_WORKER.value: {"stopped": True},
        },
    )
    ctx._node_control = fake  # noqa: SLF001
    await reconciliation.reconcile_deployment(ctx, dep)
    issued_before_stop = len(fake.issued)

    dep.desired_state = DeploymentDesiredState.STOPPED.value
    dep.generation += 1
    stop_result = await reconciliation.reconcile_deployment(ctx, dep)
    assert_golden(
        "mac",
        "command",
        "unroute_and_stop",
        {
            "reconcile_result": stop_result,
            "phase": dep.phase,
            "commands": [_cmd_record(c) for c in fake.issued[issued_before_stop:]],
        },
    )


async def test_command_cleanup_after_force_delete(
    dbsession: AsyncSession,
) -> None:
    env, _node, dep = await _seed_fixed_mac_stack(dbsession, env_status=EnvironmentStatus.READY.value)
    # Seed a pending cleanup entry as force-delete leaves on the environment, then run env reconcile.
    env.observed_status_json = {
        "native": {
            "cleanup": {
                str(dep.id): {
                    "node_id": str(_FIXED_NODE_ID),
                    "deployment_name": dep.name,
                    "public_port": 8100,
                    "since": "2026-12-13T00:00:00+00:00",
                    "commands": {},
                }
            }
        }
    }
    await dbsession.flush()
    ctx = ReconciliationContext(
        session=dbsession,
        control_planes=ControlPlaneService(dbsession),
        environments=EnvironmentService(dbsession),
        deployments=DeploymentService(dbsession),
    )
    fake = SealingFakeNodeControl(
        dbsession,
        results={
            NodeCommandType.STAGE_NATIVE_RUNTIME.value: {
                "staged": True,
                "runtime_root": "/var/db/fadenstack/runtimes/vllm0.34.0",
            },
            NodeCommandType.MODEL_TLS_ROUTE.value: {"removed": True},
            NodeCommandType.STOP_NATIVE_WORKER.value: {"stopped": True},
        },
    )
    ctx._node_control = fake  # noqa: SLF001
    reconcile_result = await reconciliation.reconcile_environment(ctx, env)
    assert_golden(
        "mac",
        "command",
        "cleanup",
        {
            "reconcile_result": reconcile_result,
            "commands": [_cmd_record(c) for c in fake.issued],
        },
    )


# ── Runtime choice (step 5 changes these two on purpose) ──────────────────


async def test_api_runtime_get(
    golden_authed_app: FastAPI, client: AsyncClient, dbsession: AsyncSession,
) -> None:
    env, _mac, _model = await _env_with_mac(client, dbsession, name="mac-rt-get")
    r = await client.get(f"{API}/environments/{env['id']}/runtime")
    assert_golden("mac", "api", "runtime_get", {"status": r.status_code, "body": r.json()})


async def test_api_runtime_post(
    golden_authed_app: FastAPI, client: AsyncClient, dbsession: AsyncSession,
) -> None:
    env, _mac, _model = await _env_with_mac(client, dbsession, name="mac-rt-post")
    r = await client.post(
        f"{API}/environments/{env['id']}/runtime",
        json={"runtime": "faden-native-vllm-metal-darwin-arm64-vllm0.34.0"},
    )
    assert_golden("mac", "api", "runtime_post", {"status": r.status_code, "body": r.json()})
