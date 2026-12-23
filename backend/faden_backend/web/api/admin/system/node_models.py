"""The models in a machine's own store: list them, and delete one (``services/nodes/machine_models.py``).

Listing reads what the server has stored; it never waits on the machine. Deleting
queues ``remove_model`` for the machine and answers 202 with the command.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession
from starlette import status

from faden_backend.db.dependencies import get_db_session
from faden_backend.db.models.users import User
from faden_backend.services.nodes import machine_models
from faden_backend.services.nodes.service import NodeControlService
from faden_backend.web.api.admin.system.schema import NodeCommandDTO
from faden_backend.web.api.admin.system.views import get_node_control_service
from faden_backend.web.api.rbac import require_permission

router = APIRouter()


class MachineModelDTO(BaseModel):
    """One model in a machine's store."""

    model_id: uuid.UUID
    name: str
    hf_repo_id: str | None
    status: str
    size_bytes: int
    status_message: str | None
    updated_at: datetime
    in_use: bool


class MachineModelsDTO(BaseModel):
    """A machine's models, and whether its agent can delete them."""

    removable: bool
    models: list[MachineModelDTO]


def _http(exc: machine_models.MachineModelsError) -> HTTPException:
    return HTTPException(status_code=exc.status, detail=exc.message)


@router.get("/nodes/{node_id}/models", response_model=MachineModelsDTO, name="system_node_models_list")
async def system_node_models_list(
    node_id: uuid.UUID,
    _user: Annotated[User, Depends(require_permission("system.nodes", "read"))],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> MachineModelsDTO:
    """The models the server knows to be in this machine's store."""
    try:
        removable, models = await machine_models.list_models(session, node_id)
    except machine_models.MachineModelsError as exc:
        raise _http(exc) from None
    return MachineModelsDTO(
        removable=removable,
        models=[MachineModelDTO(**model.__dict__) for model in models],
    )


@router.delete(
    "/nodes/{node_id}/models/{model_id}",
    response_model=NodeCommandDTO,
    status_code=status.HTTP_202_ACCEPTED,
    name="system_node_model_remove",
)
async def system_node_model_remove(
    node_id: uuid.UUID,
    model_id: uuid.UUID,
    user: Annotated[User, Depends(require_permission("system.node_commands", "manage"))],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    service: Annotated[NodeControlService, Depends(get_node_control_service)],
) -> NodeCommandDTO:
    """Delete one model from the machine's store: the machine is told, and reports back."""
    try:
        command = await machine_models.remove(
            session, service, node_id=node_id, model_id=model_id, actor_id=user.id,
        )
    except machine_models.MachineModelsError as exc:
        raise _http(exc) from None
    return NodeCommandDTO(**service.serialize_command(command))
