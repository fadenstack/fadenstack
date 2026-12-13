"""HTTP behaviour at the inference driver seam."""

import uuid

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from faden_backend.db.models.inference import InferenceEnvironmentNode
from faden_backend.db.models.node_control import InfraNode
from faden_backend.services.inference.registry import registry
from tests.test_inference_api import authed_fapp, superuser  # noqa: F401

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
