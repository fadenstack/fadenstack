"""The models in a machine's own store: listing them, and deleting one from the console (a Mac)."""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from faden_backend.db.dao.node_control_dao import NodeControlDAO
from faden_backend.db.models.containers import AuditEvent
from faden_backend.db.models.inference import (
    DeploymentDesiredState,
    DeploymentPhase,
    InferenceControlPlane,
    InferenceDeployment,
    InferenceEnvironment,
    InferenceEnvironmentNode,
    ModelAvailability,
    ModelAvailabilityStatus,
)
from faden_backend.db.models.llm import LLMModel, ModelSource, ModelStatus
from faden_backend.db.models.node_control import InfraNode, InfraNodeCommand, NodeCommandType
from faden_backend.db.models.users import User
from faden_backend.services.nodes import machine_models
from faden_backend.services.nodes.service import NodeControlService
from tests.test_inference_observability_api import _seed_roles, _set_user
from tests.test_native_bundles import MAC

pytestmark = pytest.mark.anyio()

URL = "/api/admin/system/nodes"


async def _mac(session: AsyncSession, *, remove: bool = True, level: int = 2) -> InfraNode:
    caps = dict(MAC, model_remove=level) if remove else dict(MAC)
    node = InfraNode(agent_id=f"mac-{uuid.uuid4().hex[:8]}", host="192.0.2.30", status="healthy", capabilities_json=caps)
    session.add(node)
    await session.flush()
    return node


async def _model(session: AsyncSession, repo: str | None = "org/tiny") -> LLMModel:
    model = LLMModel(
        display_name=f"tiny-{uuid.uuid4().hex[:6]}", source=ModelSource.HUGGINGFACE,
        status=ModelStatus.AVAILABLE, hf_repo_id=repo, hf_revision="main",
    )
    session.add(model)
    await session.flush()
    return model


async def _copy(session: AsyncSession, node: InfraNode, model: LLMModel, size: int = 4096) -> ModelAvailability:
    row = ModelAvailability(
        model_id=model.id, node_id=node.id, status=ModelAvailabilityStatus.READY.value, size_bytes=size,
    )
    session.add(row)
    await session.flush()
    return row


async def _deploy(
    session: AsyncSession, node: InfraNode, model: LLMModel, *, desired: str, phase: str,
) -> InferenceDeployment:
    plane = InferenceControlPlane(name=f"cp-{uuid.uuid4().hex[:6]}", driver="vllm-metal")
    session.add(plane)
    await session.flush()
    env = InferenceEnvironment(control_plane_id=plane.id, name=f"env-{uuid.uuid4().hex[:6]}")
    session.add(env)
    await session.flush()
    session.add(InferenceEnvironmentNode(environment_id=env.id, node_id=node.id, role="head"))
    deployment = InferenceDeployment(
        environment_id=env.id, model_id=model.id, name=f"dep-{uuid.uuid4().hex[:6]}",
        desired_state=desired, phase=phase,
    )
    session.add(deployment)
    await session.flush()
    return deployment


def _control(session: AsyncSession) -> NodeControlService:
    return NodeControlService(
        NodeControlDAO(session), pepper="pepper", enrollment_ttl_minutes=60, default_command_timeout_sec=90,
    )


async def _actor(session: AsyncSession) -> User:
    user = User(
        email=f"admin-{uuid.uuid4().hex}@test.local", hashed_password="x",  # noqa: S106
        is_verified=True, is_active=True, is_superuser=True,
    )
    session.add(user)
    await session.flush()
    return user


async def test_the_list_names_each_copy_and_what_a_deployment_still_uses(dbsession: AsyncSession) -> None:
    mac = await _mac(dbsession)
    idle, served, stopped = [await _model(dbsession, f"org/{name}") for name in ("idle", "served", "stopped")]
    for model in (idle, served, stopped):
        await _copy(dbsession, mac, model)
    await _deploy(dbsession, mac, served, desired=DeploymentDesiredState.ACTIVE.value, phase=DeploymentPhase.RUNNING.value)
    await _deploy(dbsession, mac, stopped, desired=DeploymentDesiredState.STOPPED.value, phase=DeploymentPhase.STOPPED.value)
    removable, models = await machine_models.list_models(dbsession, mac.id)
    assert removable is True
    in_use = {m.model_id: m.in_use for m in models}
    assert in_use == {idle.id: False, served.id: True, stopped.id: False}
    assert all(m.size_bytes == 4096 and m.status == "ready" for m in models)

    linux = await _mac(dbsession, remove=False)
    assert (await machine_models.list_models(dbsession, linux.id)) == (False, [])
    # The 0.7.4 Mac agent (level 1) deleted only the model's folder and left its shared files.
    preview = await _mac(dbsession, level=1)
    assert (await machine_models.list_models(dbsession, preview.id))[0] is False


async def test_a_delete_queues_remove_model_and_records_who_asked(dbsession: AsyncSession) -> None:
    mac, model, actor = await _mac(dbsession), await _model(dbsession), await _actor(dbsession)
    await _copy(dbsession, mac, model)
    control = _control(dbsession)
    command = await machine_models.remove(dbsession, control, node_id=mac.id, model_id=model.id, actor_id=actor.id)
    assert command.command_type == NodeCommandType.REMOVE_MODEL.value == "remove_model"
    assert command.payload_json == {"model_id": str(model.id), "hf_repo_id": "org/tiny"}
    # A second click while the first is under way gets the same command.
    again = await machine_models.remove(dbsession, control, node_id=mac.id, model_id=model.id, actor_id=actor.id)
    assert again.id == command.id
    events = (
        await dbsession.execute(
            select(AuditEvent).where(AuditEvent.action == machine_models.AUDIT_ACTION).order_by(AuditEvent.seq)
        )
    ).scalars().all()
    assert len(events) == 2 and events[0].actor_id == actor.id and events[0].target_id == str(mac.id)
    assert json.loads(events[0].metadata_json) == {"model_id": str(model.id), "command_id": str(command.id)}


@pytest.mark.parametrize(
    ("case", "status", "words"),
    [
        ("no_capability", 409, "Update the agent"),
        ("not_on_machine", 404, "not on this machine"),
        ("no_repo", 409, "no Hugging Face name"),
        ("in_use", 409, "Stop it first"),
        ("no_machine", 404, "not in the list"),
    ],
)
async def test_a_delete_is_refused_with_a_sentence(dbsession: AsyncSession, case: str, status: int, words: str) -> None:
    mac = await _mac(dbsession, remove=case != "no_capability")
    model = await _model(dbsession, repo=None if case == "no_repo" else "org/tiny")
    if case != "not_on_machine":
        await _copy(dbsession, mac, model)
    if case == "in_use":
        await _deploy(dbsession, mac, model, desired=DeploymentDesiredState.ACTIVE.value, phase=DeploymentPhase.FAILED.value)
    node_id = uuid.uuid4() if case == "no_machine" else mac.id
    with pytest.raises(machine_models.MachineModelsError, match=words) as refused:
        await machine_models.remove(dbsession, _control(dbsession), node_id=node_id, model_id=model.id, actor_id=None)
    assert refused.value.status == status
    commands = (await dbsession.execute(select(InfraNodeCommand).where(InfraNodeCommand.node_id == mac.id))).all()
    assert commands == []


async def _command(session: AsyncSession, node: InfraNode, model: LLMModel) -> InfraNodeCommand:
    return await machine_models.remove(session, _control(session), node_id=node.id, model_id=model.id, actor_id=None)


async def test_the_copy_is_forgotten_when_the_machine_reports_it_gone(dbsession: AsyncSession) -> None:
    mac, model = await _mac(dbsession), await _model(dbsession)
    await _copy(dbsession, mac, model)
    command = await _command(dbsession, mac, model)
    await _control(dbsession).record_command_result(
        node_id=mac.id, command_id=command.id,
        payload={"success": True, "result": {"removed": True, "model_dir_name": "models--org--tiny", "freed_bytes": 4096}},
    )
    assert (await machine_models.list_models(dbsession, mac.id))[1] == []


async def test_a_failed_delete_keeps_the_copy_and_says_why(dbsession: AsyncSession) -> None:
    mac, model = await _mac(dbsession), await _model(dbsession)
    await _copy(dbsession, mac, model)
    command = await _command(dbsession, mac, model)
    await _control(dbsession).record_command_result(
        node_id=mac.id, command_id=command.id,
        payload={"success": False, "error_message": "model_in_use: a native worker is using it; stop it first."},
    )
    (listed,) = (await machine_models.list_models(dbsession, mac.id))[1]
    assert listed.status == "ready"
    # The machine's own text can name paths on it: a fixed sentence is stored instead.
    assert listed.status_message == "Not deleted: a worker on the machine still uses the model."


async def test_models_sharing_a_repository_are_checked_and_forgotten_together(dbsession: AsyncSession) -> None:
    """The machine keeps one folder per repository, and a Mac's disk ignores case."""
    mac = await _mac(dbsession)
    model, twin = await _model(dbsession, "org/tiny"), await _model(dbsession, "Org/Tiny")
    await _copy(dbsession, mac, model)
    await _copy(dbsession, mac, twin)
    deployment = await _deploy(
        dbsession, mac, twin, desired=DeploymentDesiredState.ACTIVE.value, phase=DeploymentPhase.PENDING.value,
    )
    assert {m.model_id: m.in_use for m in (await machine_models.list_models(dbsession, mac.id))[1]} == {
        model.id: True, twin.id: True,
    }
    with pytest.raises(machine_models.MachineModelsError, match="same files"):
        await _command(dbsession, mac, model)
    deployment.desired_state = DeploymentDesiredState.STOPPED.value
    deployment.phase = DeploymentPhase.STOPPED.value
    await dbsession.flush()
    command = await _command(dbsession, mac, model)
    await _control(dbsession).record_command_result(
        node_id=mac.id, command_id=command.id, payload={"success": True, "result": {"removed": True}},
    )
    assert (await machine_models.list_models(dbsession, mac.id))[1] == []


async def test_the_routes_list_and_delete(fastapi_app: FastAPI, client: AsyncClient, dbsession: AsyncSession) -> None:
    mac, model = await _mac(dbsession), await _model(dbsession)
    _set_user(fastapi_app, await _actor(dbsession))
    await _copy(dbsession, mac, model)
    await dbsession.commit()
    listed = await client.get(f"{URL}/{mac.id}/models")
    assert listed.status_code == 200, listed.text
    body: dict[str, Any] = listed.json()
    assert body["removable"] is True and [m["model_id"] for m in body["models"]] == [str(model.id)]
    gone = await client.delete(f"{URL}/{mac.id}/models/{model.id}")
    assert gone.status_code == 202, gone.text
    assert gone.json()["command_type"] == "remove_model"
    missing = await client.delete(f"{URL}/{mac.id}/models/{uuid.uuid4()}")
    assert missing.status_code == 404 and "not on this machine" in missing.json()["detail"]


async def test_the_routes_need_their_permissions(
    client: AsyncClient, fastapi_app: FastAPI, dbsession: AsyncSession,
) -> None:
    """Reading needs system.nodes:read; deleting needs system.node_commands:manage, which a viewer lacks."""
    viewer, outsider = await _seed_roles(dbsession)
    mac, model = await _mac(dbsession), await _model(dbsession)
    await _copy(dbsession, mac, model)
    await dbsession.commit()
    _set_user(fastapi_app, outsider)
    assert (await client.get(f"{URL}/{mac.id}/models")).status_code == 403
    assert (await client.delete(f"{URL}/{mac.id}/models/{model.id}")).status_code == 403
    _set_user(fastapi_app, viewer)
    assert (await client.get(f"{URL}/{mac.id}/models")).status_code == 200
    assert (await client.delete(f"{URL}/{mac.id}/models/{model.id}")).status_code == 403
    commands = (await dbsession.execute(select(InfraNodeCommand).where(InfraNodeCommand.node_id == mac.id))).all()
    assert commands == []
