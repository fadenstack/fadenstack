"""G2 characterization (golden) tests for the Mac (``standalone``) driver.

Every expected JSON file in ``mac/`` was recorded from the unchanged base commit.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from faden_backend.db.models.node_control import InfraNode
from tests.golden.conftest import assert_golden
from tests.test_native_bundles import MAC

pytestmark = pytest.mark.anyio()

API = "/api/inference"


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
