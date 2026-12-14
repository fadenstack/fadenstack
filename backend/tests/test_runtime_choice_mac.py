"""Runtime selection through the API for a Mac environment."""

import uuid
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from faden_backend.db.models.inference import InferenceControlPlane, InferenceEnvironment, InferenceEnvironmentNode
from faden_backend.db.models.node_control import InfraNode
from tests.test_inference_api import API, authed_fapp, superuser  # noqa: F401 (fixtures)
from tests.test_native_bundles import MAC

pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("authed_fapp")]

MAC_RUNTIME = "faden-native-vllm-metal-darwin-arm64-vllm0.34.0"
RAY_RUNTIME = "faden-ray-vllm-gb10-ray2.58-vllm0.31.0"


async def make_environment(
    session: AsyncSession, *, driver: str, capabilities: dict[str, Any],
) -> InferenceEnvironment:
    suffix = uuid.uuid4().hex[:8]
    plane = InferenceControlPlane(name=f"plane-{suffix}", driver=driver)
    node = InfraNode(
        agent_id=f"node-{suffix}", host="192.0.2.9", status="healthy", capabilities_json=capabilities,
    )
    session.add_all([plane, node])
    await session.flush()
    env = InferenceEnvironment(control_plane_id=plane.id, name=f"env-{suffix}", desired_state="running")
    session.add(env)
    await session.flush()
    session.add(InferenceEnvironmentNode(environment_id=env.id, node_id=node.id, role="head"))
    await session.flush()
    return env


@pytest.fixture()
async def mac_environment(dbsession: AsyncSession) -> InferenceEnvironment:
    return await make_environment(dbsession, driver="vllm-metal", capabilities=MAC)


def runtime_url(env: InferenceEnvironment) -> str:
    return f"{API}/environments/{env.id}/runtime"


async def test_mac_lists_and_defaults_to_the_shipped_runtime(
    client: AsyncClient, mac_environment: InferenceEnvironment,
) -> None:
    response = await client.get(runtime_url(mac_environment))

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["runs"] == [MAC_RUNTIME]
    assert body["update"] is None
    assert [runtime["bundle_id"] for runtime in body["runtimes"]] == [MAC_RUNTIME]
    runtime = body["runtimes"][0]
    assert runtime["default"] is True
    assert runtime["channel"] == "stable"
    assert runtime["vllm_version"] == "0.34.0"


async def test_mac_accepts_its_runtime_and_refuses_a_ray_runtime(
    client: AsyncClient, mac_environment: InferenceEnvironment,
) -> None:
    url = runtime_url(mac_environment)
    accepted = await client.post(url, json={"runtime": MAC_RUNTIME})
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["runs"] == [MAC_RUNTIME]

    refused = await client.post(url, json={"runtime": RAY_RUNTIME})
    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"] == (
        "No machine of this cluster can run faden-ray-vllm-gb10-ray2.58-vllm0.31.0: it is built for other hardware."
    )
