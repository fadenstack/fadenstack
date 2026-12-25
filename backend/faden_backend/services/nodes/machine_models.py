"""The models a machine holds in its own store, and deleting one from the console.

The server tracks each copy in ``model_availability``: one row per model and
machine, written when a copy or a download on the machine reports back. A
copy stays on the machine when its deployment goes, so its store fills up.

Deleting sends the machine ``remove_model``. Only an agent that advertises
``model_remove`` takes it (the native runtime on a Mac); any other agent would
answer it as an unknown command, so it is not sent there. An agent at level 1
deleted only the model's folder, so the server asks for level 2. The agent deletes
the model's folder and each shared file no other model links to, and refuses
while a worker serves the model. The row goes when the agent reports success;
a failure is written on the row and the copy stays listed.

The machine's folder is named after the Hugging Face repository, and several
model records can share one (a revision each, or the same name in another
case: a Mac's disk ignores case). So the checks and the clean-up go by
repository: a model is in use when any model from its repository is, and a
delete forgets every such copy on that machine.

ASVS 5.0 V8.2.1 (the route checks the permission on every request) and V16.3.3
(the request is recorded in the audit log, with who asked).
"""

from __future__ import annotations

import json
import logging
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import delete, func, or_, select

from faden_backend.db.dao.audit_dao import AuditDAO
from faden_backend.db.models.containers import AuditResult
from faden_backend.db.models.inference import (
    DeploymentDesiredState,
    DeploymentPhase,
    InferenceDeployment,
    InferenceEnvironmentNode,
    ModelAvailability,
)
from faden_backend.db.models.llm import LLMModel
from faden_backend.db.models.node_control import InfraNode, InfraNodeCommand, NodeCommandType

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from faden_backend.services.nodes.service import NodeControlService

log = logging.getLogger(__name__)

#: What an agent advertises when it takes ``remove_model``, and the level asked for: 2 also
#: deletes the shared files no other model links to. Level 1 (the 0.7.4 Mac agent) left them.
CAPABILITY = "model_remove"
CAPABILITY_LEVEL = 2
AUDIT_ACTION = "nodes.model_remove"
#: A deployment in one of these phases, and not wanted active, no longer needs its copy.
_AT_REST = (DeploymentPhase.STOPPED.value, DeploymentPhase.DELETED.value, DeploymentPhase.FAILED.value)


class MachineModelsError(Exception):
    """Refused, with the HTTP status the route answers and a sentence for the console."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


@dataclass(frozen=True)
class MachineModel:
    """One model in a machine's store, as the console lists it."""

    model_id: uuid.UUID
    name: str
    hf_repo_id: str | None
    status: str
    size_bytes: int
    status_message: str | None
    updated_at: datetime
    #: A deployment on this machine still serves it (or is meant to): deleting is refused.
    in_use: bool


def can_remove(node: InfraNode) -> bool:
    """Whether the machine's agent takes ``remove_model``."""
    caps = node.capabilities_json if isinstance(node.capabilities_json, dict) else {}
    try:
        return int(caps.get(CAPABILITY) or 0) >= CAPABILITY_LEVEL
    except (TypeError, ValueError):
        return False


def _repo_key(repo: str | None) -> str:
    return (repo or "").strip().lower()


async def _repos_in_use(session: AsyncSession, node_id: uuid.UUID) -> set[str]:
    """The repositories a deployment on one of this machine's clusters serves, or is meant to."""
    rows = await session.execute(
        select(LLMModel.hf_repo_id)
        .join(InferenceDeployment, InferenceDeployment.model_id == LLMModel.id)
        .join(
            InferenceEnvironmentNode,
            InferenceEnvironmentNode.environment_id == InferenceDeployment.environment_id,
        )
        .where(
            InferenceEnvironmentNode.node_id == node_id,
            or_(
                InferenceDeployment.desired_state == DeploymentDesiredState.ACTIVE.value,
                InferenceDeployment.phase.not_in(_AT_REST),
            ),
        )
    )
    return {_repo_key(repo) for (repo,) in rows.all() if repo}


async def _same_repo(session: AsyncSession, repo: str) -> list[uuid.UUID]:
    """Every model whose files the machine keeps in the same folder as *repo*'s."""
    same = func.lower(LLMModel.hf_repo_id) == _repo_key(repo)
    rows = await session.execute(select(LLMModel.id).where(same))
    return list(rows.scalars().all())


async def _node(session: AsyncSession, node_id: uuid.UUID) -> InfraNode:
    node = await session.get(InfraNode, node_id)
    if node is None:
        raise MachineModelsError(404, "This machine is not in the list.")
    return node


async def list_models(session: AsyncSession, node_id: uuid.UUID) -> tuple[bool, list[MachineModel]]:
    """Whether the machine can delete models, and the models in its store, by name."""
    node = await _node(session, node_id)
    rows = await session.execute(
        select(ModelAvailability, LLMModel)
        .join(LLMModel, LLMModel.id == ModelAvailability.model_id)
        .where(ModelAvailability.node_id == node_id)
        .order_by(LLMModel.display_name)
    )
    in_use = await _repos_in_use(session, node_id)
    models = [
        MachineModel(
            model_id=model.id,
            name=model.display_name,
            hf_repo_id=model.hf_repo_id,
            status=str(row.status),
            size_bytes=int(row.size_bytes or 0),
            status_message=row.status_message,
            updated_at=row.updated_at,
            in_use=_repo_key(model.hf_repo_id) in in_use,
        )
        for row, model in rows.all()
    ]
    return can_remove(node), models


async def remove(
    session: AsyncSession,
    node_control: NodeControlService,
    *,
    node_id: uuid.UUID,
    model_id: uuid.UUID,
    actor_id: uuid.UUID | None,
) -> InfraNodeCommand:
    """Send the machine ``remove_model`` for one model, and record who asked."""
    node = await _node(session, node_id)
    if not can_remove(node):
        raise MachineModelsError(
            409, "This machine's agent does not delete models from the console. Update the agent first.",
        )
    row = (
        await session.execute(
            select(ModelAvailability).where(
                ModelAvailability.node_id == node_id, ModelAvailability.model_id == model_id,
            )
        )
    ).scalar_one_or_none()
    model = await session.get(LLMModel, model_id)
    if row is None or model is None:
        raise MachineModelsError(404, "This model is not on this machine.")
    if not model.hf_repo_id:
        raise MachineModelsError(
            409, "This model has no Hugging Face name, so the machine cannot find its folder.",
        )
    if _repo_key(model.hf_repo_id) in await _repos_in_use(session, node_id):
        raise MachineModelsError(
            409,
            "A deployment on this machine serves this model, or another with the same files. Stop it first.",
        )

    command = await node_control.issue_command(
        node_id=node_id,
        command_type=NodeCommandType.REMOVE_MODEL.value,
        payload={"model_id": str(model_id), "hf_repo_id": model.hf_repo_id},
        issued_by=actor_id,
        correlation_id=None,
        timeout_sec=600,
        # A second click while the first is under way gets the same command.
        idempotency_key=f"remove_model:{model_id}",
    )
    await AuditDAO(session).log(
        action=AUDIT_ACTION,
        target_type="infra_node",
        target_id=str(node_id),
        result=AuditResult.ALLOW,
        actor_id=actor_id,
        severity="normal",
        metadata_json=json.dumps({"model_id": str(model_id), "command_id": str(command.id)}),
    )
    return command


async def record_result(
    session: AsyncSession, *, command: InfraNodeCommand, success: bool, payload: dict[str, Any],
) -> None:
    """The machine answered ``remove_model``: forget the copies, or say why they stayed.

    The machine's own error text is not stored: it can name paths on the machine.
    """
    sent = command.payload_json or {}
    try:
        model_id = uuid.UUID(str(sent.get("model_id")))
    except ValueError:
        log.warning("remove_model command %s names no model", command.id)
        return
    repo = str(sent.get("hf_repo_id") or "")
    models = (await _same_repo(session, repo) if repo else []) or [model_id]
    where = (ModelAvailability.node_id == command.node_id, ModelAvailability.model_id.in_(models))
    if success:
        await session.execute(delete(ModelAvailability).where(*where))
        return
    error = str(payload.get("error_message") or "")
    reason = (
        "a worker on the machine still uses the model"
        if error.startswith("model_in_use")
        else "the machine refused; its agent log says why"
    )
    for row in (await session.execute(select(ModelAvailability).where(*where))).scalars():
        row.status_message = f"Not deleted: {reason}."
    await session.flush()
