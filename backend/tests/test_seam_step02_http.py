"""HTTP behaviour at the inference driver seam."""

import uuid

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from faden_backend.db.models.inference import InferenceEnvironmentNode
from faden_backend.db.models.node_control import InfraNode
from tests.seam_test_driver.conftest import seam_authed_app  # noqa: F401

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
