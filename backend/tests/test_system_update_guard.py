"""System updates (Install, Reboot Now) wait until a machine serves no model copies.

``services/nodes/update_guard.py`` refuses from what the server stores; the route answers 409 and,
once the check passed, tells the machine so (``drain_checked``), which checks again (agent
``dispatcher.py``). The console cannot send that key itself.
"""

from __future__ import annotations

import uuid

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from faden_backend.db.models.inference import InferenceEnvironmentNode
from faden_backend.db.models.llm import LLMRuntime, RuntimeStatus
from faden_backend.db.models.node_control import InfraNode, InfraNodeCommand
from faden_backend.db.models.users import User, current_active_user
from faden_backend.services.nodes.update_guard import system_update_refusal
from tests.test_cluster_membership import _cluster, _machine
from tests.test_runtime_guard import _provider_and_model

pytestmark = pytest.mark.anyio


async def _runtime_on(dbsession: AsyncSession, node: InfraNode, status: RuntimeStatus) -> LLMRuntime:
    provider_id, model_id = await _provider_and_model(dbsession)
    runtime = LLMRuntime(
        id=uuid.uuid4(), name=f"rt-{uuid.uuid4().hex[:6]}", provider_id=provider_id, model_id=model_id,
        status=status, desired_state="running", execution_target="local", openai_compat=True,
        container_ref="c-1", provider_config={}, generic_config={}, assigned_node_id=node.id,
    )
    dbsession.add(runtime)
    await dbsession.flush()
    return runtime


async def _set_drain(dbsession: AsyncSession, node: InfraNode, drain: dict[str, object] | None) -> None:
    member = (await dbsession.execute(
        select(InferenceEnvironmentNode).where(InferenceEnvironmentNode.node_id == node.id),
    )).scalar_one()
    node.draining = drain is not None
    member.observed_json = {"drain": drain} if drain else {}
    await dbsession.flush()


async def test_a_machine_that_serves_nothing_may_update(dbsession: AsyncSession) -> None:
    node = await _machine(dbsession, "192.0.2.10")
    assert await system_update_refusal(dbsession, node) is None
    await _runtime_on(dbsession, node, RuntimeStatus.STOPPED)
    assert await system_update_refusal(dbsession, node) is None, "a stopped runtime runs nothing"


@pytest.mark.parametrize("status", [RuntimeStatus.CREATING, RuntimeStatus.STARTING, RuntimeStatus.RUNNING,
                                    RuntimeStatus.STOPPING])
async def test_a_runtime_of_its_own_stops_it(dbsession: AsyncSession, status: RuntimeStatus) -> None:
    node = await _machine(dbsession, "192.0.2.11")
    runtime = await _runtime_on(dbsession, node, status)
    refusal = await system_update_refusal(dbsession, node)
    assert refusal is not None
    assert runtime.name in refusal
    assert "a drain does not move them" in refusal


async def test_a_cluster_member_waits_for_its_drain(dbsession: AsyncSession) -> None:
    env, head, worker = await _cluster(dbsession, status="ready")
    assert "Drain it first" in (await system_update_refusal(dbsession, worker) or "")

    await _set_drain(dbsession, worker, {"state": "moving", "left": 2})
    assert "still draining: 2 copies left" in (await system_update_refusal(dbsession, worker) or "")

    for done in ("drained", "leaving"):
        await _set_drain(dbsession, worker, {"state": done, "left": 0})
        assert await system_update_refusal(dbsession, worker) is None

    head_refusal = await system_update_refusal(dbsession, head)
    assert head_refusal is not None
    assert f"Stop {env.name} first" in head_refusal


async def test_a_stopped_cluster_serves_nothing(dbsession: AsyncSession) -> None:
    env, head, worker = await _cluster(dbsession, status="stopped")
    env.desired_state = "stopped"
    await dbsession.flush()
    assert await system_update_refusal(dbsession, head) is None
    assert await system_update_refusal(dbsession, worker) is None


async def test_a_cluster_meant_to_run_and_not_up(dbsession: AsyncSession) -> None:
    _env, _head, worker = await _cluster(dbsession, status="pending")
    assert "pending right now" in (await system_update_refusal(dbsession, worker) or "")
    # Never started: a drain keeps no record there, only the flag (membership.start_drain).
    worker.draining = True
    await dbsession.flush()
    assert await system_update_refusal(dbsession, worker) is None

    _env, _head, failed = await _cluster(dbsession, status="failed")
    failed.draining = True
    await dbsession.flush()
    assert "failed right now" in (await system_update_refusal(dbsession, failed) or ""), "copies may still run"


async def _superuser(dbsession: AsyncSession, fastapi_app: FastAPI) -> None:
    user = User(email=f"su-{uuid.uuid4().hex}@test.local", hashed_password="x",
                is_verified=True, is_active=True, is_superuser=True)
    dbsession.add(user)
    await dbsession.flush()
    fastapi_app.dependency_overrides[current_active_user] = lambda: user


async def test_the_route_refuses_and_tells_the_machine_once_checked(
    client: AsyncClient, fastapi_app: FastAPI, dbsession: AsyncSession,
) -> None:
    await _superuser(dbsession, fastapi_app)
    _env, _head, worker = await _cluster(dbsession, status="ready")
    url = f"/api/admin/system/nodes/{worker.id}/commands"

    refused = await client.post(url, json={"command_type": "apply_system_updates", "payload": {"scope": "all"}})
    assert refused.status_code == 409, refused.text
    assert "Drain it first" in refused.json()["detail"]

    forged = await client.post(url, json={"command_type": "apply_system_updates",
                                          "payload": {"scope": "all", "drain_checked": True}})
    assert forged.status_code == 422, "the console cannot say the check passed"

    checked = await client.post(url, json={"command_type": "check_system_updates", "payload": {}})
    assert checked.status_code == 200, "checking for updates changes nothing and stays allowed"

    await _set_drain(dbsession, worker, {"state": "drained", "left": 0})
    sent = await client.post(url, json={"command_type": "apply_system_updates",
                                        "payload": {"scope": "system", "reboot_policy": "if_required"}})
    assert sent.status_code == 200, sent.text
    command = await dbsession.get(InfraNodeCommand, uuid.UUID(sent.json()["id"]))
    assert command is not None
    assert command.payload_json == {"scope": "system", "reboot_policy": "if_required", "drain_checked": True}
