"""Admission checks for Ray environments and deployments."""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from faden_backend.db.dao.node_control_dao import NodeControlDAO
from faden_backend.db.models.inference import InferenceEnvironment
from faden_backend.services.inference import ray_tls
from faden_backend.services.inference.contracts import AdmissionRefused
from faden_backend.services.inference.drivers.ray.addresses import machine_addresses
from faden_backend.services.inference.drivers.ray.deployment import RayDeploymentManager as BaseRayDeploymentManager
from faden_backend.services.inference.drivers.ray.environment import RayEnvironmentManager as BaseRayEnvironmentManager
from faden_backend.services.inference.drivers.ray.schemas import (
    NEW_CLUSTER_PORTS,
    NEW_CLUSTER_SETTINGS,
    EnvironmentConfigRefused,
    RayEnvironmentConfig,
    check_environment_config,
)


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

    async def prepare_config(
        self, session: AsyncSession, current: InferenceEnvironment | None, config: dict[str, Any] | None
    ) -> dict[str, Any] | None:
        """Apply defaults to new clusters and check changes to cluster settings."""
        if current is None:
            # Existing clusters keep their ports and TLS settings. The caller's settings win.
            config = {**NEW_CLUSTER_PORTS, **NEW_CLUSTER_SETTINGS, **(config or {})}
        try:
            check_environment_config(
                config,
                machine_addresses=await machine_addresses(session, current) if current else [],
                previous=(current.config_json or {}) if current else None,
            )
        except EnvironmentConfigRefused as exc:
            raise AdmissionRefused(str(exc)) from exc
        return config


class RayDeploymentManager(BaseRayDeploymentManager):
    """Ray lifecycle and deployment admission."""

    async def admit(
        self, session: AsyncSession, environment: InferenceEnvironment, spec: dict[str, Any],
        *, previous: dict[str, Any] | None = None,
    ) -> None:
        """Accept a deployment after shared spec validation."""
