"""HTTP behaviour at the inference driver seam."""

import uuid

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from faden_backend.db.models.inference import InferenceEnvironmentNode
from faden_backend.db.models.node_control import InfraNode
from faden_backend.services.inference.registry import registry
from tests.test_inference_api import (
    authed_fapp,  # noqa: F401
    good_spec,
    make_control_plane,
    make_environment,
    make_model,
    superuser,  # noqa: F401
)

pytestmark = pytest.mark.anyio()
API = "/api/inference"


async def test_mac_readiness_names_driver(
    authed_fapp: FastAPI, client: AsyncClient, dbsession: AsyncSession,
) -> None:
    plane = await client.post(f"{API}/control-planes", json={"name": "mac-cp", "driver": "vllm-metal"})
    assert plane.status_code == 201, plane.text
    env = await client.post(f"{API}/environments", json={"control_plane_id": plane.json()["id"], "name": "mac"})
    assert env.status_code == 201, env.text
    env_id = env.json()["id"]
    node = InfraNode(agent_id="mac-platform", host="192.0.2.1", status="healthy",
                     capabilities_json={"os": "Darwin", "machine": "riscv64"})
    dbsession.add(node)
    await dbsession.flush()
    dbsession.add(InferenceEnvironmentNode(environment_id=uuid.UUID(env_id), node_id=node.id, role="head"))
    await dbsession.flush()

    plan = await client.post(f"{API}/environments/{env_id}/plan", params={"validate": "false"})
    assert plan.status_code == 200, plan.text
    assert plan.json()["runtime"]["node_results"][str(node.id)] == (
        "No certified Mac (vLLM Metal) runtime bundle for this platform (riscv64)"
    )


class ConfigManager:
    async def prepare_config(self, session, current, config):
        if current is None:
            return {"prepared_for": "create", **(config or {})}
        return {"prepared_for": current.name, **config}


class ConfigDriver:
    key = "config-contract"
    label = "Config contract"
    environment_manager = ConfigManager()


class NoConfigHookDriver:
    key = "config-pass-through"
    label = "Config pass-through"
    environment_manager = object()


@pytest.mark.parametrize(
    ("driver", "expected_create", "expected_update"),
    [
        (NoConfigHookDriver, {"setting": "first"}, {"setting": "second"}),
        (
            ConfigDriver,
            {"prepared_for": "create", "setting": "first"},
            {"prepared_for": "config-env", "setting": "second"},
        ),
    ],
)
async def test_environment_config(
    authed_fapp: FastAPI, client: AsyncClient, monkeypatch: pytest.MonkeyPatch,
    driver: type, expected_create: dict, expected_update: dict,
) -> None:
    monkeypatch.setattr(registry, "_drivers", registry._drivers.copy())
    registry.register(driver.key, driver)
    plane = await client.post(f"{API}/control-planes", json={"name": "config-cp", "driver": driver.key})
    assert plane.status_code == 201, plane.text
    env = await client.post(
        f"{API}/environments",
        json={"control_plane_id": plane.json()["id"], "name": "config-env", "config": {"setting": "first"}},
    )
    assert env.status_code == 201, env.text
    assert env.json()["config"] == expected_create

    url = f"{API}/environments/{env.json()['id']}"
    updated = await client.patch(url, json={"config": {"setting": "second"}})
    assert updated.status_code == 200, updated.text
    assert updated.json()["config"] == expected_update
    stored = await client.get(url)
    assert stored.status_code == 200, stored.text
    assert stored.json()["config"] == expected_update


async def test_standalone_requires_a_registered_entry_point(
    authed_fapp: FastAPI, client: AsyncClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delitem(registry._drivers, "vllm-metal")
    response = await client.post(f"{API}/environments/standalone", json={"node_id": str(uuid.uuid4())})
    assert response.status_code == 501, response.text
    assert response.json() == {"detail": "No registered driver sets up an environment on a single machine."}


async def test_deployment_spec_is_validated_before_admission(
    authed_fapp: FastAPI, client: AsyncClient, dbsession: AsyncSession,
) -> None:
    plane = await make_control_plane(client, driver="vllm-metal")
    env = await make_environment(client, plane["id"])
    model = await make_model(dbsession)
    response = await client.post(
        f"{API}/deployments",
        json={
            "environment_id": env["id"],
            "model_id": str(model),
            "name": "invalid-spec",
            "spec": good_spec(api_version="inference.fadenstack.com/v999"),
        },
    )
    assert response.status_code == 409, response.text
    assert response.json() == {
        "detail": "invalid deployment spec: unsupported or missing api_version: 'inference.fadenstack.com/v999'",
    }


async def test_unregistered_environment_keeps_ray_tls_member_check(
    authed_fapp: FastAPI, client: AsyncClient, dbsession: AsyncSession,
) -> None:
    plane = await make_control_plane(client, driver="vllm")
    env = await client.post(
        f"{API}/environments",
        json={"control_plane_id": plane["id"], "name": "unregistered-tls", "config": {"ray_tls": True}},
    )
    assert env.status_code == 201, env.text
    node = InfraNode(agent_id="legacy-agent", host="192.0.2.2", status="healthy", capabilities_json={})
    dbsession.add(node)
    await dbsession.flush()

    response = await client.post(
        f"{API}/environments/{env.json()['id']}/nodes",
        json={"node_id": str(node.id), "role": "head"},
    )
    assert response.status_code == 409, response.text
    assert response.json() == {
        "detail": "Ray TLS needs agent 0.1.18 or later on every machine of the cluster; update 192.0.2.2 "
                  "(re-run the install line), or switch Ray TLS off for this cluster.",
    }


@pytest.mark.parametrize(
    ("providers_registered", "detail"),
    [
        (True, "Only a deployment on a Test driver or Mac (vLLM Metal) environment can be force-deleted."),
        (False, "Only a deployment on a standalone environment can be force-deleted."),
    ],
)
async def test_force_delete_lists_capable_drivers_in_key_order(
    authed_fapp: FastAPI, client: AsyncClient, dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch,
    providers_registered: bool, detail: str,
) -> None:
    if providers_registered:
        mac_driver = registry.get("vllm-metal")
        assert mac_driver is not None
        other_driver = type("OtherDriver", (mac_driver,), {"label": "Test driver", "entry_points": {}})
        monkeypatch.setattr(registry, "_drivers", registry._drivers.copy())
        registry.register("a-force-test", other_driver)
    else:
        monkeypatch.delitem(registry._drivers, "vllm-metal")

    plane = await make_control_plane(client)
    env = await make_environment(client, plane["id"])
    model = await make_model(dbsession)
    deployment = await client.post(
        f"{API}/deployments",
        json={
            "environment_id": env["id"],
            "model_id": str(model),
            "name": "force-delete",
            "spec": good_spec(),
        },
    )
    assert deployment.status_code == 201, deployment.text
    response = await client.delete(f"{API}/deployments/{deployment.json()['id']}", params={"force": "true"})
    assert response.status_code == 409, response.text
    assert response.json() == {"detail": detail}
