"""System updates (Install, Reboot Now) wait until a machine serves no model copies.

``services/nodes/update_guard.py`` refuses from what the server stores; the route answers 409. Where
the stored state proves the drain is done, the route tells the machine so (``drain_checked``); the
machine checks again either way (agent ``dispatcher.py``). The console cannot send that key itself.
A drain is not stopped under an update the machine already has (``membership.stop_drain``).
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncGenerator

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy import delete, select
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from faden_backend.db.dao.node_control_dao import NodeControlDAO
from faden_backend.db.models.inference import (
    InferenceAdoption,
    InferenceControlPlane,
    InferenceEnvironment,
    InferenceEnvironmentNode,
)
from faden_backend.db.models.llm import LLMRuntime, RuntimeStatus
from faden_backend.db.models.node_control import InfraNode, InfraNodeCommand, NodeCommandStatus
from faden_backend.db.models.users import User, current_active_user
from faden_backend.services.inference import membership
from faden_backend.services.inference.membership import MembershipError
from faden_backend.services.nodes.service import DispatchClaim, NodeControlService
from faden_backend.services.nodes.update_guard import UpdateCheck, system_update_check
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


async def _set_drain(dbsession: AsyncSession, node: InfraNode, drain: dict[str, object] | None,
                     *, draining: bool = True) -> None:
    members = (await dbsession.execute(
        select(InferenceEnvironmentNode).where(InferenceEnvironmentNode.node_id == node.id),
    )).scalars().all()
    node.draining = draining
    for member in members:
        member.observed_json = {"drain": drain} if drain else {}
    await dbsession.flush()


async def _also_in(dbsession: AsyncSession, node: InfraNode, *, status: str) -> InferenceEnvironment:
    """A second cluster *node* is a worker of."""
    head = await _machine(dbsession, "192.0.2.90")
    plane = InferenceControlPlane(name=f"cp-{uuid.uuid4().hex[:6]}", driver="ray")
    dbsession.add(plane)
    await dbsession.flush()
    env = InferenceEnvironment(control_plane_id=plane.id, name=f"zz-{uuid.uuid4().hex[:6]}", desired_state="running",
                               status=status, head_node_id=head.id, generation=1, observed_generation=1,
                               observed_status_json={})
    dbsession.add(env)
    await dbsession.flush()
    for member, role in ((head, "head"), (node, "worker")):
        dbsession.add(InferenceEnvironmentNode(environment_id=env.id, node_id=member.id, role=role, observed_json={}))
    await dbsession.flush()
    return env


async def _check(dbsession: AsyncSession, node: InfraNode) -> UpdateCheck:
    return await system_update_check(dbsession, node)


async def test_a_machine_that_serves_nothing_may_update_and_checks_ray_itself(dbsession: AsyncSession) -> None:
    node = await _machine(dbsession, "192.0.2.10")
    assert await _check(dbsession, node) == UpdateCheck(None, drain_checked=False)
    await _runtime_on(dbsession, node, RuntimeStatus.STOPPED)
    assert (await _check(dbsession, node)).refusal is None, "a stopped runtime runs nothing"


@pytest.mark.parametrize("status", [RuntimeStatus.CREATING, RuntimeStatus.STARTING, RuntimeStatus.RUNNING,
                                    RuntimeStatus.STOPPING])
async def test_a_runtime_of_its_own_stops_it(dbsession: AsyncSession, status: RuntimeStatus) -> None:
    node = await _machine(dbsession, "192.0.2.11")
    runtime = await _runtime_on(dbsession, node, status)
    refusal = (await _check(dbsession, node)).refusal
    assert refusal is not None
    assert runtime.name in refusal
    assert "a drain does not move it" in refusal


async def test_a_routed_vllm_container_stops_it(dbsession: AsyncSession) -> None:
    node = await _machine(dbsession, "192.0.2.12")
    adoption = InferenceAdoption(node_id=node.id, container_name="vllm-a", alias="qwen-local",
                                 served_model_name="qwen", base_url="http://192.0.2.12:8000/v1", state="routed")
    dbsession.add(adoption)
    await dbsession.flush()
    refusal = (await _check(dbsession, node)).refusal
    assert refusal is not None
    assert "qwen-local" in refusal
    assert "Stop routing it" in refusal

    adoption.state = "released"
    await dbsession.flush()
    assert (await _check(dbsession, node)).refusal is None, "no longer routed by Fadenstack"


async def test_a_cluster_member_waits_for_its_drain(dbsession: AsyncSession) -> None:
    env, head, worker = await _cluster(dbsession, status="ready")
    assert "Drain it first" in ((await _check(dbsession, worker)).refusal or "")

    await _set_drain(dbsession, worker, {"state": "moving", "left": 2})
    assert "still draining: 2 copies left" in ((await _check(dbsession, worker)).refusal or "")
    await _set_drain(dbsession, worker, {"state": "starting"})
    assert "still draining. Wait" in ((await _check(dbsession, worker)).refusal or "")

    for done in ("drained", "leaving"):
        await _set_drain(dbsession, worker, {"state": done, "left": 0})
        assert await _check(dbsession, worker) == UpdateCheck(None, drain_checked=True)

    head_refusal = (await _check(dbsession, head)).refusal
    assert head_refusal is not None
    assert f"Stop {env.name} first" in head_refusal


async def test_a_drain_that_failed_or_is_undone_says_so(dbsession: AsyncSession) -> None:
    env, _head, worker = await _cluster(dbsession, status="ready")
    await _set_drain(dbsession, worker, {"state": "failed", "message": "The copy did not start elsewhere."})
    refusal = (await _check(dbsession, worker)).refusal or ""
    assert refusal == (
        f"Draining {worker.agent_id} out of {env.name} failed: The copy did not start elsewhere. "
        "Stop the drain and drain it again."
    )

    await _set_drain(dbsession, worker, {"state": "resuming", "ray_drained": True}, draining=False)
    assert "is rejoining" in ((await _check(dbsession, worker)).refusal or "")


async def test_a_machine_marked_draining_with_no_drain_record_is_told_how_to_get_out(
    dbsession: AsyncSession,
) -> None:
    # Not in Ray when the drain started: no record, and nothing will empty it.
    env, _head, worker = await _cluster(dbsession, status="ready")
    await _set_drain(dbsession, worker, None)
    refusal = (await _check(dbsession, worker)).refusal or ""
    assert "has no drain for it" in refusal
    assert f"Stop {env.name}, or remove {worker.agent_id} from it" in refusal


async def test_a_stopped_cluster_is_proof_only_once_it_has_stopped(dbsession: AsyncSession) -> None:
    env, head, worker = await _cluster(dbsession, status="stopped")
    env.desired_state = "stopped"
    await dbsession.flush()
    assert await _check(dbsession, head) == UpdateCheck(None, drain_checked=True)
    assert await _check(dbsession, worker) == UpdateCheck(None, drain_checked=True)

    env.status = "ready"  # meant to stop, still tearing down
    await dbsession.flush()
    assert await _check(dbsession, worker) == UpdateCheck(None, drain_checked=False)


async def test_a_cluster_meant_to_run_and_not_up(dbsession: AsyncSession) -> None:
    _env, _head, worker = await _cluster(dbsession, status="pending")
    assert "pending right now" in ((await _check(dbsession, worker)).refusal or "")
    # Never started, or no head bound: a drain keeps no record, only the flag. Unproven.
    await _set_drain(dbsession, worker, None)
    assert await _check(dbsession, worker) == UpdateCheck(None, drain_checked=False)

    _env, _head, failed = await _cluster(dbsession, status="failed")
    await _set_drain(dbsession, failed, None)
    assert "failed right now" in ((await _check(dbsession, failed)).refusal or ""), "copies may still run"


async def test_every_cluster_the_machine_is_in_counts(dbsession: AsyncSession) -> None:
    _env, _head, worker = await _cluster(dbsession, status="ready")
    other = await _also_in(dbsession, worker, status="ready")
    await _set_drain(dbsession, worker, {"state": "drained", "left": 0})
    member = (await dbsession.execute(select(InferenceEnvironmentNode).where(
        InferenceEnvironmentNode.node_id == worker.id, InferenceEnvironmentNode.environment_id == other.id,
    ))).scalar_one()
    member.observed_json = {}
    await dbsession.flush()
    refusal = (await _check(dbsession, worker)).refusal or ""
    assert other.name in refusal, "drained out of one cluster, not out of the other"

    other.desired_state = "stopped"
    other.status = "stopped"
    await dbsession.flush()
    assert await _check(dbsession, worker) == UpdateCheck(None, drain_checked=True)


async def test_stopping_a_drain_cancels_a_queued_update_and_waits_for_a_running_one(
    dbsession: AsyncSession,
) -> None:
    _env, _head, worker = await _cluster(dbsession, status="ready")
    await _set_drain(dbsession, worker, {"state": "drained", "left": 0, "ray_drained": True})
    queued = InfraNodeCommand(node_id=worker.id, command_type="apply_system_updates", status="queued",
                              idempotency_key=f"u-{uuid.uuid4().hex}", payload_json={"drain_checked": True})
    running = InfraNodeCommand(node_id=worker.id, command_type="apply_system_updates", status="running",
                               idempotency_key=f"u-{uuid.uuid4().hex}", payload_json={"drain_checked": True})
    dbsession.add_all([queued, running])
    await dbsession.flush()

    with pytest.raises(MembershipError, match="System updates are being installed"):
        await membership.stop_drain(dbsession, worker.id)
    assert worker.draining is True

    running.status = NodeCommandStatus.SUCCEEDED.value
    await dbsession.flush()
    await membership.stop_drain(dbsession, worker.id)
    assert queued.status == NodeCommandStatus.CANCELED.value
    assert worker.draining is False


async def test_dispatch_locks_the_commands_it_changes(
    dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Dispatch and stop_drain change the same rows: one waits, then reads the status again.
    seen: list[str] = []
    execute = dbsession.execute

    async def recording(statement: object, *args: object, **kwargs: object) -> object:
        seen.append(str(statement.compile(dialect=postgresql.dialect())))  # type: ignore[attr-defined]
        return await execute(statement, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(dbsession, "execute", recording)
    await NodeControlDAO(dbsession).list_pending_commands(node_id=uuid.uuid4())
    assert seen[-1].rstrip().endswith("FOR UPDATE")


# -- dispatch and stopping the drain at the same moment, on two connections --------------------


@pytest.fixture
async def committed(_engine: AsyncEngine) -> AsyncGenerator[tuple[async_sessionmaker[AsyncSession], uuid.UUID]]:
    """A draining machine with a queued update, committed (two connections must see it); removed after."""
    factory = async_sessionmaker(_engine, expire_on_commit=False)
    async with factory() as setup:
        node = InfraNode(agent_id=f"race-{uuid.uuid4().hex[:6]}", host="192.0.2.60", status="healthy",
                         capabilities_json={}, draining=True)
        setup.add(node)
        await setup.flush()
        setup.add(InfraNodeCommand(node_id=node.id, command_type="apply_system_updates", status="queued",
                                   idempotency_key=f"u-{uuid.uuid4().hex}", payload_json={"drain_checked": True}))
        await setup.commit()
        node_id = node.id
    try:
        yield factory, node_id
    finally:
        async with factory() as cleanup:
            await cleanup.execute(delete(InfraNode).where(InfraNode.id == node_id))  # commands go with it
            await cleanup.commit()


def _dispatcher(session: AsyncSession) -> NodeControlService:
    return NodeControlService(
        NodeControlDAO(session), pepper="test-pepper", enrollment_ttl_minutes=60, default_command_timeout_sec=60,
    )


async def _update_status(factory: async_sessionmaker[AsyncSession], node_id: uuid.UUID) -> str:
    async with factory() as look:
        return (await look.execute(
            select(InfraNodeCommand.status).where(InfraNodeCommand.node_id == node_id),
        )).scalar_one()


async def _still_waiting(task: asyncio.Task[object]) -> bool:
    await asyncio.sleep(0.5)
    return not task.done()


async def test_an_update_marked_for_sending_holds_back_stopping_the_drain(
    committed: tuple[async_sessionmaker[AsyncSession], uuid.UUID],
) -> None:
    factory, node_id = committed
    async with factory() as stream, factory() as console:
        claimed: list[DispatchClaim] = []
        sent = await _dispatcher(stream).list_commands_for_dispatch(node_id=node_id, claimed=claimed)
        assert len(sent) == len(claimed) == 1
        # Stopping the drain now waits on the row, then finds the update on its way, not queued.
        stopping = asyncio.create_task(membership.stop_drain(console, node_id))
        assert await _still_waiting(stopping)  # type: ignore[arg-type]
        await stream.commit()  # before the send, so no lock is held over the network
        with pytest.raises(MembershipError, match="System updates are being installed"):
            await stopping
        await console.rollback()
    assert await _update_status(factory, node_id) == "dispatched"

    # The send fails: the update is queued again, and stopping the drain cancels it.
    async with factory() as stream:
        await _dispatcher(stream).release_unsent(claimed)
        await stream.commit()
    assert await _update_status(factory, node_id) == "queued"
    async with factory() as console:
        await membership.stop_drain(console, node_id)
        await console.commit()
    assert await _update_status(factory, node_id) == "canceled"


async def test_an_update_cancelled_by_stopping_the_drain_is_never_sent(
    committed: tuple[async_sessionmaker[AsyncSession], uuid.UUID],
) -> None:
    factory, node_id = committed
    async with factory() as stream, factory() as console:
        await membership.stop_drain(console, node_id)  # the queued update is locked and cancelled
        dispatching = asyncio.create_task(_dispatcher(stream).list_commands_for_dispatch(node_id=node_id))
        assert await _still_waiting(dispatching)  # type: ignore[arg-type]
        await console.commit()
        # PostgreSQL reads the status again after the lock: cancelled, so nothing goes out.
        assert await dispatching == []
        await stream.commit()
    assert await _update_status(factory, node_id) == "canceled"


async def test_a_release_leaves_what_an_earlier_connection_sent(dbsession: AsyncSession) -> None:
    node = InfraNode(agent_id=f"rel-{uuid.uuid4().hex[:6]}", host="192.0.2.61", status="healthy", capabilities_json={})
    dbsession.add(node)
    await dbsession.flush()
    earlier = InfraNodeCommand(node_id=node.id, command_type="apply_system_updates", status="dispatched",
                               idempotency_key=f"u-{uuid.uuid4().hex}", payload_json={})
    now = InfraNodeCommand(node_id=node.id, command_type="apply_system_updates", status="queued",
                           idempotency_key=f"u-{uuid.uuid4().hex}", payload_json={})
    dbsession.add_all([earlier, now])
    await dbsession.flush()
    service = _dispatcher(dbsession)
    claimed: list[DispatchClaim] = []
    await service.list_commands_for_dispatch(node_id=node.id, unacked=True, claimed=claimed)
    assert [claim.command_id for claim in claimed] == [now.id]
    await service.release_unsent(claimed)
    await dbsession.refresh(earlier)
    await dbsession.refresh(now)
    assert (earlier.status, now.status) == ("dispatched", "queued")
    assert now.dispatched_at is None


async def test_a_failed_send_does_not_queue_again_what_a_newer_connection_sent(dbsession: AsyncSession) -> None:
    # The old connection marks the update and its send fails; the machine connects again before the old
    # connection releases it, and the new hello_ack sends it again. The machine may have it now.
    node = InfraNode(agent_id=f"rel-{uuid.uuid4().hex[:6]}", host="192.0.2.62", status="healthy", capabilities_json={})
    dbsession.add(node)
    await dbsession.flush()
    update = InfraNodeCommand(node_id=node.id, command_type="apply_system_updates", status="queued",
                              idempotency_key=f"u-{uuid.uuid4().hex}", payload_json={})
    dbsession.add(update)
    await dbsession.flush()
    service = _dispatcher(dbsession)
    old: list[DispatchClaim] = []
    await service.list_commands_for_dispatch(node_id=node.id, claimed=old)
    newer: list[DispatchClaim] = []
    again = await service.list_dispatchable_commands(node_id=node.id, claimed=newer)
    assert [item["id"] for item in again] == [str(update.id)] and newer == []
    await dbsession.flush()
    await service.release_unsent(old)
    await dbsession.refresh(update)
    assert update.status == "dispatched"


async def _superuser(dbsession: AsyncSession, fastapi_app: FastAPI) -> None:
    user = User(email=f"su-{uuid.uuid4().hex}@test.local", hashed_password="x",  # noqa: S106 - a test user
                is_verified=True, is_active=True, is_superuser=True)
    dbsession.add(user)
    await dbsession.flush()
    fastapi_app.dependency_overrides[current_active_user] = lambda: user


async def test_the_route_refuses_and_tells_the_machine_only_what_it_proved(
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

    reserved = await client.post(url, json={"command_type": "check_system_updates", "payload": {},
                                            "idempotency_key": f"sync-profile-{worker.id}-none"})
    assert reserved.status_code == 422, "the profile sync's keys are its own"

    checked = await client.post(url, json={"command_type": "check_system_updates", "payload": {}})
    assert checked.status_code == 200, "checking for updates changes nothing and stays allowed"

    await _set_drain(dbsession, worker, {"state": "drained", "left": 0})
    sent = await client.post(url, json={"command_type": "apply_system_updates",
                                        "payload": {"scope": "system", "reboot_policy": "if_required"}})
    assert sent.status_code == 200, sent.text
    command = await dbsession.get(InfraNodeCommand, uuid.UUID(sent.json()["id"]))
    assert command is not None
    assert command.payload_json == {"scope": "system", "reboot_policy": "if_required", "drain_checked": True}
    # Longer than the machine's own step limits: timed out early, it would no longer hold back stop_drain.
    assert command.timeout_sec == 4200

    longer = await client.post(url, json={"command_type": "apply_system_updates", "payload": {"scope": "all"},
                                          "timeout_sec": 7200})
    assert longer.status_code == 200, longer.text
    assert longer.json()["timeout_sec"] == 7200


async def test_a_machine_in_no_cluster_gets_no_drain_confirmation(
    client: AsyncClient, fastapi_app: FastAPI, dbsession: AsyncSession,
) -> None:
    # A Ray cluster found on it and not taken over has no record here: the machine's own check decides.
    await _superuser(dbsession, fastapi_app)
    node = await _machine(dbsession, "192.0.2.13")
    sent = await client.post(f"/api/admin/system/nodes/{node.id}/commands",
                             json={"command_type": "apply_system_updates", "payload": {"scope": "all"}})
    assert sent.status_code == 200, sent.text
    command = await dbsession.get(InfraNodeCommand, uuid.UUID(sent.json()["id"]))
    assert command is not None
    assert command.payload_json == {"scope": "all"}
