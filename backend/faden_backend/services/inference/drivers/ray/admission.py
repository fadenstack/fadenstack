"""Admission checks for Ray environments and deployments."""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from faden_backend.db.dao.inference_dao import EnvironmentNodeDAO
from faden_backend.db.dao.node_control_dao import NodeControlDAO
from faden_backend.db.models.inference import InferenceDeployment, InferenceEnvironment
from faden_backend.services.inference import ray_tls
from faden_backend.services.inference.contracts import AdmissionRefused
from faden_backend.services.inference.drivers.ray import machine_caps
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
        await self._check_machine_caps(session, current, config)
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


    @staticmethod
    async def _check_machine_caps(
        session: AsyncSession, current: InferenceEnvironment | None, config: dict[str, Any] | None,
    ) -> None:
        """Refuse a cap that is not a share, or that names no machine of the cluster.

        A value the cluster already has passes, so saving other settings of a
        cluster that lost a machine since does not fail here.
        """
        config = config or {}
        previous = (current.config_json or {}) if current is not None else {}
        caps = config.get("machine_caps")
        host = config.get("server_host_machine")
        if caps in (None, {}) and host is None:
            return
        if caps is not None and not isinstance(caps, dict):
            raise AdmissionRefused("machine_caps must be an object of machine ids and shares.")
        machines = await EnvironmentNodeDAO(session).machines(current.id) if current is not None else []
        ids = {str(m.id) for m in machines}
        old_caps = previous.get("machine_caps") or {}
        for node_id, share in (caps or {}).items():
            if old_caps.get(node_id) == share:
                continue
            number = share if isinstance(share, (int, float)) and not isinstance(share, bool) else None
            if number is None or not 0 < number <= 1:
                raise AdmissionRefused(
                    f"machine_caps for {node_id} must be a share above 0 and at most 1 (0.7 is 70 %)."
                )
            if str(node_id) not in ids:
                raise AdmissionRefused(f"machine_caps names {node_id}, which is not a machine of this cluster.")
        if host is not None and host != previous.get("server_host_machine") and str(host) not in ids:
            raise AdmissionRefused(
                f"server_host_machine names {host}, which is not a machine of this cluster."
            )

class RayDeploymentManager(BaseRayDeploymentManager):
    """Ray lifecycle and deployment admission."""

    async def admit(
        self, session: AsyncSession, environment: InferenceEnvironment, spec: dict[str, Any],
        *, previous: dict[str, Any] | None = None,
    ) -> None:
        """Accept a new deployment after shared spec validation.

        Refused: copies pinned to the head while it runs no models
        (``head_runs_models`` off), where Ray would never place them, and
        copies that take a capped machine past its cap (``machine_caps``).

        A deployment that asks for no share of its whole accelerators' memory
        first gets the room its capped machine has left, written into *spec*
        (``machine_caps.fill_default_share``).
        """
        await self._refuse_head_pin(session, environment, spec)
        await machine_caps.fill_default_share(session, environment, spec)
        await machine_caps.check(session, environment, spec)

    async def admit_change(
        self, session: AsyncSession, environment: InferenceEnvironment, deployment: InferenceDeployment,
        spec: dict[str, Any], *, desired_state: str | None,
    ) -> None:
        """Accept a change of a deployment: a new spec, or a start (``contracts.DeploymentManager``).

        The rules of :meth:`admit`, for what the change adds: a larger share,
        more copies, a start, or a move onto a capped machine. A copy already
        pinned to the head keeps its pin through other changes.
        """
        before = _pin(dict(deployment.spec_json or {}))
        if _pin(spec) != before:
            await self._refuse_head_pin(session, environment, spec)
        await machine_caps.check(
            session, environment, spec,
            desired_state=desired_state,
            previous=dict(deployment.spec_json or {}),
            previous_state=deployment.desired_state,
            deployment_id=deployment.id,
        )

    @staticmethod
    async def _refuse_head_pin(session: AsyncSession, environment: InferenceEnvironment, spec: dict[str, Any]) -> None:
        if RayEnvironmentConfig.model_validate(environment.config_json or {}).head_runs_models:
            return
        pin = _pin(spec)
        if not pin or environment.head_node_id is None:
            return
        head = await NodeControlDAO(session).get_node_by_id(environment.head_node_id)
        if head is not None and machine_caps.machine_named([head], pin) is not None:
            raise AdmissionRefused(
                "The head machine runs no models on this cluster: Run models on the head machine is off. "
                "Pin the copies to another machine, or switch it on."
            )


def _pin(spec: dict[str, Any]) -> str:
    """The machine a spec pins its copies to, as written, or ''."""
    return str(((spec.get("resources") or {}).get("replica") or {}).get("machine") or "").strip().lower()
