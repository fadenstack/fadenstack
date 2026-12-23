"""Backend-neutral contracts for the neutral inference domain.

These protocols are the seams through which future driver implementations
(Phase 2's ``RayDriver`` and friends) plug in.  They are deliberately small
and carry **no** Ray-specific types: concrete drivers import Ray only inside
their own modules and stay behind these contracts.

* :class:`InferenceDriver` — control-plane level capability discovery.
* :class:`DeploymentOrchestrator` — lifecycle of a single deployment.
* :class:`EnvironmentManager` — lifecycle of a whole environment.

The orchestration methods take a ``ctx`` (a ``ReconciliationContext`` defined
in ``reconciliation.py``) plus the relevant ORM record.  Phase 1 ships only
the contracts — no implementations are registered.
"""

from __future__ import annotations

import uuid
from typing import Protocol

from sqlalchemy.ext.asyncio import AsyncSession

from faden_backend.db.models.inference import (
    InferenceControlPlane,
    InferenceDeployment,
    InferenceEnvironment,
)
from faden_backend.services.inference.capabilities import CapabilityDocument
from faden_backend.services.inference.observability import (
    DeploymentMetrics,
    EnvironmentMetrics,
    LogPage,
    LogSource,
    ObservabilityUnsupported,
)
from faden_backend.services.inference.schemas import InferenceDeploymentSpecV1Alpha1


class AdmissionRefused(ValueError):
    """An operator-facing refusal from an inference driver hook."""


class InferenceDriver(Protocol):
    """Protocol shared by all backend control-plane drivers.

    A driver is identified by ``key`` (e.g. ``"ray"``) and is registered in
    :class:`DriverRegistry`.  Implementations must be importable without
    pulling their backend as a top-level dependency.
    """

    key: str
    label: str
    environment_manager: EnvironmentManager | None
    deployment_manager: DeploymentManager | None

    async def probe(self, control_plane: InferenceControlPlane) -> dict:
        """
        Report connectivity/health for a control plane.

        :param control_plane: the target control plane record.
        :return: an arbitrary JSON-safe status document.
        """
        ...  # pragma: no cover

    async def capabilities(self, environment: InferenceEnvironment) -> CapabilityDocument:
        """
        Report the environment's capabilities.

        :param environment: the target environment record.
        :return: a structured capability document.
        """
        ...  # pragma: no cover

    async def logs(
        self,
        session: AsyncSession,
        deployment: InferenceDeployment,
        *,
        source: LogSource,
        node_id: str | None = None,
        replica_id: str | None = None,
        tail: int = 200,
        since: str | None = None,
        cursor: str | None = None,
        node_control: object | None = None,
    ) -> LogPage:
        """
        Read a page of normalized logs for *deployment*.

        Drivers translate their backend's output into :class:`LogPage`; no
        backend-native shape may cross this boundary (Phase 6, "Logs").

        :raises ObservabilityUnsupported: the driver has no log surface.
        """
        raise ObservabilityUnsupported(getattr(self, "key", "unknown"), "logs")

    async def deployment_metrics(
        self,
        session: AsyncSession,
        deployment: InferenceDeployment,
        *,
        node_control: object | None = None,
    ) -> DeploymentMetrics:
        """
        Aggregate the Serve application and replica tiers for *deployment*.

        :raises ObservabilityUnsupported: the driver has no metrics surface.
        """
        raise ObservabilityUnsupported(getattr(self, "key", "unknown"), "deployment_metrics")

    async def environment_metrics(
        self,
        session: AsyncSession,
        environment: InferenceEnvironment,
        *,
        node_control: object | None = None,
    ) -> EnvironmentMetrics:
        """
        Aggregate the cluster tier for *environment*.

        :raises ObservabilityUnsupported: the driver has no metrics surface.
        """
        raise ObservabilityUnsupported(getattr(self, "key", "unknown"), "environment_metrics")


class DeploymentOrchestrator(Protocol):
    """Protocol for planning and applying a single deployment."""

    async def validate(self, session: AsyncSession, spec: InferenceDeploymentSpecV1Alpha1) -> None:
        """
        Validate a deployment spec against the current environment.

        :param session: active DB session (used for capability lookups only).
        :param spec: the candidate spec.
        :raises ValueError: if the spec is invalid for this environment.
        """
        ...  # pragma: no cover

    async def plan(self, session: AsyncSession, spec: InferenceDeploymentSpecV1Alpha1) -> dict:
        """
        Compile a spec into a backend-specific plan document.

        :param session: active DB session.
        :param spec: the deployment spec.
        :return: a JSON-safe plan dict (the Ray compiler's output).
        """
        ...  # pragma: no cover

    async def apply(self, session: AsyncSession, deployment: InferenceDeployment) -> None:
        """Apply the desired state for a deployment to the backend."""
        ...  # pragma: no cover

    async def observe(self, session: AsyncSession, deployment: InferenceDeployment) -> dict:
        """
        Observe the live state of a deployment.

        :return: a JSON-safe observation document.
        """
        ...  # pragma: no cover

    async def delete(self, session: AsyncSession, deployment: InferenceDeployment) -> None:
        """Tear down a deployment on the backend."""
        ...  # pragma: no cover


class EnvironmentManager(Protocol):
    """Protocol for reconciling an entire environment."""

    async def reconcile_environment(self, session: AsyncSession, environment: InferenceEnvironment) -> None:
        """Drive an environment toward its desired state."""
        ...  # pragma: no cover

    async def admit_member(
        self, session: AsyncSession, environment: InferenceEnvironment, node_id: uuid.UUID
    ) -> None:
        """Optional hook that raises AdmissionRefused if the member cannot join."""
        ...

    async def prepare_config(
        self, session: AsyncSession, current: InferenceEnvironment | None, config: dict | None
    ) -> dict | None:
        """Optional hook that prepares config or raises AdmissionRefused."""
        ...


class DeploymentManager(Protocol):
    """Protocol for reconciling and admitting deployments."""

    async def reconcile_deployment(self, session: AsyncSession, deployment: InferenceDeployment) -> None:
        """Drive a deployment toward its desired state."""
        ...

    async def admit(
        self, session: AsyncSession, environment: InferenceEnvironment, spec: dict, *, previous=None
    ) -> None:
        """Optional hook that raises AdmissionRefused if the spec cannot be admitted."""
        ...

    async def admit_change(
        self, session: AsyncSession, environment: InferenceEnvironment, deployment: InferenceDeployment,
        spec: dict, *, desired_state: str | None,
    ) -> None:
        """Optional hook that raises AdmissionRefused if a change of *deployment* cannot be admitted.

        Called before a new spec or a start is stored, with the spec and
        desired state the deployment will have; *deployment* still holds the
        ones it has. ``admit`` covers a new deployment only.
        """
        ...

    async def request_force_delete(
        self, session: AsyncSession, deployment: InferenceDeployment, environment: InferenceEnvironment
    ) -> None:
        """Optional hook that raises AdmissionRefused if force delete cannot go ahead."""
        ...
