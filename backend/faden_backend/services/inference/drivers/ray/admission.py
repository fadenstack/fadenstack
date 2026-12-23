"""Admission checks for Ray environments and deployments."""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from faden_backend.db.dao.inference_dao import EnvironmentNodeDAO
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
        await self._check_head_runs_models(session, current, config)
        return config

    @staticmethod
    async def _check_head_runs_models(
        session: AsyncSession, current: InferenceEnvironment | None, config: dict[str, Any] | None,
    ) -> None:
        """Refuse taking the head's accelerator out where no other machine is left for the models.

        A head started with ``--num-gpus 0`` leaves the models only the other
        machines; a cluster of one machine would accept every deployment and
        start none. Keeping the value a cluster already has passes, so saving
        other settings of a cluster that lost machines since does not fail here.
        """
        if (config or {}).get("head_runs_models", True) is not False:
            return
        if current is not None and (current.config_json or {}).get("head_runs_models") is False:
            return
        machines = await EnvironmentNodeDAO(session).machines(current.id) if current is not None else []
        if len(machines) < 2:
            raise AdmissionRefused(
                "head_runs_models can be switched off only on a cluster of two or more machines: "
                "the head would offer Ray no accelerator, and no other machine would run the models."
            )


class RayDeploymentManager(BaseRayDeploymentManager):
    """Ray lifecycle and deployment admission."""

    async def admit(
        self, session: AsyncSession, environment: InferenceEnvironment, spec: dict[str, Any],
        *, previous: dict[str, Any] | None = None,
    ) -> None:
        """Accept a deployment after shared spec validation.

        A cluster whose head offers Ray no accelerator (``head_runs_models``
        off) refuses copies pinned to the head: Ray would never place them.
        """
        if RayEnvironmentConfig.model_validate(environment.config_json or {}).head_runs_models:
            return
        pin = str(((spec.get("resources") or {}).get("replica") or {}).get("machine") or "").strip().lower()
        if not pin or environment.head_node_id is None:
            return
        head = await NodeControlDAO(session).get_node_by_id(environment.head_node_id)
        if head is None:
            return
        names = {str(head.id), str(head.agent_id or ""), str(head.host or "").removeprefix("host=")}
        if pin in {n.strip().lower() for n in names if n}:
            raise AdmissionRefused(
                "The head machine runs no models on this cluster: Run models on the head machine is off. "
                "Pin the copies to another machine, or switch it on."
            )
