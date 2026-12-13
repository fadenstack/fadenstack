"""Admission checks for Ray environments and deployments."""

from __future__ import annotations

import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from faden_backend.db.dao.node_control_dao import NodeControlDAO
from faden_backend.db.models.inference import InferenceEnvironment
from faden_backend.services.inference import ray_tls
from faden_backend.services.inference.contracts import AdmissionRefused
from faden_backend.services.inference.drivers.ray.environment import RayEnvironmentManager as BaseRayEnvironmentManager
from faden_backend.services.inference.drivers.ray.schemas import RayEnvironmentConfig


class RayEnvironmentManager(BaseRayEnvironmentManager):
    """Ray lifecycle and environment admission."""

    async def admit_member(
        self, session: AsyncSession, environment: InferenceEnvironment, node_id: uuid.UUID
    ) -> None:
        """Refuse a machine that cannot apply the environment's Ray TLS settings."""
        if not RayEnvironmentConfig.model_validate(environment.config_json or {}).ray_tls:
            return
        node = await NodeControlDAO(session).get_node_by_id(node_id)
        problem = await ray_tls.member_refusal(session, environment, node)
        if problem:
            raise AdmissionRefused(problem)
