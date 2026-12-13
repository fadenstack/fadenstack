"""HTTP behaviour at the inference driver seam."""

import uuid

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from faden_backend.db.models.inference import InferenceEnvironmentNode
from faden_backend.db.models.node_control import InfraNode
from faden_backend.services.inference.registry import registry
from tests.seam_test_driver.conftest import register_seam_test_drivers, seam_authed_app  # noqa: F401
from tests.seam_test_driver.driver import SeamTestBareDriver

pytestmark = pytest.mark.anyio()
API = "/api/inference"


async def test_mac_readiness_names_driver(
    seam_authed_app: FastAPI, client: AsyncClient, dbsession: AsyncSession,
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


class ConfigDriver(SeamTestBareDriver):
    key = "seam-test-config"
    environment_manager = ConfigManager()


@pytest.mark.usefixtures("register_seam_test_drivers")
@pytest.mark.parametrize(
    ("driver", "expected_create", "expected_update"),
    [
        ("seam-test", {"setting": "first"}, {"setting": "second"}),
        (
            "seam-test-config",
            {"prepared_for": "create", "setting": "first"},
            {"prepared_for": "config-env", "setting": "second"},
        ),
    ],
)
async def test_environment_config(
    seam_authed_app: FastAPI, client: AsyncClient, monkeypatch: pytest.MonkeyPatch,
    driver: str, expected_create: dict, expected_update: dict,
) -> None:
    monkeypatch.setitem(registry._drivers, ConfigDriver.key, ConfigDriver)
    plane = await client.post(f"{API}/control-planes", json={"name": "config-cp", "driver": driver})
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
