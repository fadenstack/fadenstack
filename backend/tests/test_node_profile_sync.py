"""A machine profile reaches its machines on assign, edit, unassign and delete, with a revision the agent confirms.

The payload is ``{"profile": ..., "revision": ...}``: the agent stores ``profile`` (0.7.4 reads the same
key) and answers with the revision; 0.7.4 answers without one. The machine's ``profile_applied`` is the
revision it last confirmed, and the console shows "applied" when it equals the profile's
``sync_revision`` (frontend pages/admin/nodes/profileSync.ts).
"""

from __future__ import annotations

import uuid
from typing import Any

from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from faden_backend.db.dao.node_control_dao import NodeControlDAO
from faden_backend.db.models.node_control import (
    InfraNode,
    InfraNodeCommand,
    NodeCommandStatus,
    NodeCommandType,
)
from faden_backend.db.models.users import User, current_active_user
from faden_backend.services.nodes.service import NodeControlService

SYNC = NodeCommandType.SYNC_NODE_PROFILE.value


def _service(dbsession: AsyncSession) -> NodeControlService:
    return NodeControlService(NodeControlDAO(dbsession), pepper="p", enrollment_ttl_minutes=10,
                              default_command_timeout_sec=60)


async def _node(dbsession: AsyncSession) -> InfraNode:
    node = InfraNode(agent_id=f"a-{uuid.uuid4().hex[:6]}", host="10.0.0.1", status="healthy")
    dbsession.add(node)
    await dbsession.flush()
    return node


async def _profile(service: NodeControlService, **data: Any) -> dict[str, Any]:
    return await service.create_profile(data={"name": f"profile-{uuid.uuid4().hex[:8]}", **data})


async def _syncs(dbsession: AsyncSession, node: InfraNode) -> list[InfraNodeCommand]:
    rows = await dbsession.execute(
        select(InfraNodeCommand)
        .where(InfraNodeCommand.node_id == node.id, InfraNodeCommand.command_type == SYNC)
        .order_by(InfraNodeCommand.issued_at.asc()),
    )
    return list(rows.scalars().all())


async def _answer(service: NodeControlService, command: InfraNodeCommand, result: dict[str, Any], *,
                  success: bool = True) -> None:
    await service.record_command_result(
        node_id=command.node_id, command_id=command.id, payload={"success": success, "result": result},
    )


async def test_assign_sends_the_profile_in_the_shape_the_agent_reads(dbsession: AsyncSession) -> None:
    service = _service(dbsession)
    node = await _node(dbsession)
    profile = await _profile(service, update_config={"reboot_policy": "never"})
    assert profile["sync_revision"] == f"{profile['id']}:1"

    await service.assign_profile_to_node(node_id=node.id, profile_id=uuid.UUID(profile["id"]))
    (sync,) = await _syncs(dbsession, node)
    assert sync.payload_json["revision"] == profile["sync_revision"]
    assert sync.payload_json["profile"]["update_config"] == {"reboot_policy": "never"}
    assert sync.payload_json["profile"]["id"] == profile["id"]
    assert sync.idempotency_key == f"sync-profile-{node.id}-{profile['sync_revision']}"


async def test_an_edit_raises_the_revision_and_reaches_every_assigned_machine(dbsession: AsyncSession) -> None:
    service = _service(dbsession)
    first, second = await _node(dbsession), await _node(dbsession)
    profile = await _profile(service)
    pid = uuid.UUID(profile["id"])
    for node in (first, second):
        await service.assign_profile_to_node(node_id=node.id, profile_id=pid)

    changed = await service.update_profile(profile_id=pid, data={"update_config": {"reboot_policy": "if_required"}})
    assert changed is not None
    assert changed["sync_revision"] == f"{pid}:2"
    for node in (first, second):
        old, new = await _syncs(dbsession, node)
        assert old.status == NodeCommandStatus.CANCELED.value, "the queued older sync is replaced"
        assert new.status == NodeCommandStatus.QUEUED.value
        assert new.payload_json["revision"] == f"{pid}:2"
        assert new.payload_json["profile"]["update_config"] == {"reboot_policy": "if_required"}


async def test_a_change_the_machine_does_not_hold_sends_nothing(dbsession: AsyncSession) -> None:
    service = _service(dbsession)
    node = await _node(dbsession)
    profile = await _profile(service, update_config={"reboot_policy": "never"})
    pid = uuid.UUID(profile["id"])
    await service.assign_profile_to_node(node_id=node.id, profile_id=pid)

    same = await service.update_profile(profile_id=pid, data={"is_default": True,
                                                              "update_config": {"reboot_policy": "never"}})
    assert same is not None
    assert same["sync_revision"] == f"{pid}:1"
    assert len(await _syncs(dbsession, node)) == 1


async def test_unassign_and_delete_tell_the_machine_it_has_none(dbsession: AsyncSession) -> None:
    service = _service(dbsession)
    kept, deleted_from = await _node(dbsession), await _node(dbsession)
    profile = await _profile(service)
    pid = uuid.UUID(profile["id"])
    for node in (kept, deleted_from):
        await service.assign_profile_to_node(node_id=node.id, profile_id=pid)

    await service.unassign_profile_from_node(node_id=kept.id)
    assert (await _syncs(dbsession, kept))[-1].payload_json == {"profile": None, "revision": "none"}

    assert await service.delete_profile(profile_id=pid) is True
    assert (await _syncs(dbsession, deleted_from))[-1].payload_json == {"profile": None, "revision": "none"}
    assert deleted_from.profile_id is None


async def test_the_answer_confirms_the_revision(dbsession: AsyncSession) -> None:
    service = _service(dbsession)
    node = await _node(dbsession)
    profile = await _profile(service)
    pid = uuid.UUID(profile["id"])
    await service.assign_profile_to_node(node_id=node.id, profile_id=pid)
    (sync,) = await _syncs(dbsession, node)

    await _answer(service, sync, {"synced": False}, success=False)
    assert node.profile_applied is None, "a failed sync confirms nothing"

    await _answer(service, sync, {"synced": True, "revision": f"{pid}:1"})
    assert node.profile_applied == f"{pid}:1"
    assert service.serialize_node(node)["profile_applied"] == profile["sync_revision"]


async def test_a_0_7_4_agent_confirms_what_the_command_carried(dbsession: AsyncSession) -> None:
    """0.7.4 stores payload["profile"] and answers {"synced": True}, without a revision."""
    service = _service(dbsession)
    node = await _node(dbsession)
    profile = await _profile(service)
    await service.assign_profile_to_node(node_id=node.id, profile_id=uuid.UUID(profile["id"]))
    (sync,) = await _syncs(dbsession, node)
    await _answer(service, sync, {"synced": True})
    assert node.profile_applied == profile["sync_revision"]


async def test_a_machine_that_has_not_confirmed_gets_its_profile_again_on_connect(dbsession: AsyncSession) -> None:
    service = _service(dbsession)
    node = await _node(dbsession)
    await service.resync_profile_on_connect(node_id=node.id)
    assert await _syncs(dbsession, node) == [], "no profile and nothing confirmed: nothing to send"

    profile = await _profile(service)
    pid = uuid.UUID(profile["id"])
    node.profile_id = pid
    await dbsession.flush()
    await service.resync_profile_on_connect(node_id=node.id)
    (sync,) = await _syncs(dbsession, node)
    assert sync.payload_json["revision"] == f"{pid}:1"

    await _answer(service, sync, {"synced": True, "revision": f"{pid}:1"})
    await service.resync_profile_on_connect(node_id=node.id)
    assert len(await _syncs(dbsession, node)) == 1, "confirmed: nothing to send"

    # Unassigned while away: the queued sync is replaced by a fresh one on connect.
    node.profile_id = None
    await dbsession.flush()
    await service.resync_profile_on_connect(node_id=node.id)
    assert (await _syncs(dbsession, node))[-1].payload_json == {"profile": None, "revision": "none"}


async def test_the_api_shows_the_revision_and_what_the_machine_confirmed(
    client: AsyncClient, fastapi_app: FastAPI, dbsession: AsyncSession,
) -> None:
    user = User(email=f"su-{uuid.uuid4().hex}@test.local", hashed_password="x",
                is_verified=True, is_active=True, is_superuser=True)
    dbsession.add(user)
    node = await _node(dbsession)
    fastapi_app.dependency_overrides[current_active_user] = lambda: user

    created = (await client.post("/api/admin/system/node-profiles", json={"name": f"p-{uuid.uuid4().hex[:8]}"})).json()
    assert created["sync_revision"] == f"{created['id']}:1"
    assigned = await client.put(f"/api/admin/system/nodes/{node.id}/profile", json={"profile_id": created["id"]})
    assert assigned.status_code == 200, assigned.text
    assert "profile_applied" in assigned.json()
    assert assigned.json()["profile_applied"] is None
