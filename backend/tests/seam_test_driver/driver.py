"""Test-only third drivers (``seam-test`` and ``seam-test-bare``) for F3 conformance tests.

These classes stay strictly inside ``tests/seam_test_driver/`` and are registered only by the
test fixture in ``conftest.py``.
"""

from __future__ import annotations

from typing import Any

from faden_backend.services.inference.capabilities import CapabilityDocument
from faden_backend.services.inference.contracts import AdmissionRefused

MEMBER_REFUSAL = "Seam test driver refuses this machine."
DEPLOY_REFUSAL = "Seam test driver runs one copy."
FORCE_DELETE_REFUSAL = "Seam test driver refuses force delete."


class SeamTestEnvironmentManager:
    """In-memory environment manager: records reconcile calls, refuses every machine.

    It has no ``prepare_config``: hooks are optional, and shared code must cope without one.
    """

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def reconcile_environment(
        self,
        session: Any,
        environment: Any,
        *,
        node_control: Any = None,
    ) -> None:
        self.calls.append(
            {
                "environment_id": str(environment.id),
                "node_control": node_control is not None,
            }
        )
        environment.observed_generation = environment.generation
        environment.observed_status_json = {
            **(environment.observed_status_json or {}),
            "observation": {"driver": "seam-test", "reconciled": True},
        }

    async def admit_member(self, session: Any, environment: Any, node_id: Any) -> None:
        raise AdmissionRefused(MEMBER_REFUSAL)


class SeamTestDeploymentManager:
    """In-memory deployment manager: records reconcile calls, refuses a second copy and every force delete."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def reconcile_deployment(
        self,
        session: Any,
        deployment: Any,
        *,
        node_control: Any = None,
    ) -> None:
        self.calls.append(
            {
                "deployment_id": str(deployment.id),
                "node_control": node_control is not None,
            }
        )
        deployment.observed_generation = deployment.generation
        deployment.observed_status_json = {
            **(deployment.observed_status_json or {}),
            "observation": {"driver": "seam-test", "reconciled": True},
        }

    async def admit(
        self,
        session: Any,
        environment: Any,
        spec: dict[str, Any],
        *,
        previous: dict[str, Any] | None = None,
    ) -> None:
        if ((spec.get("scale") or {}).get("replicas") or 1) != 1:
            raise AdmissionRefused(DEPLOY_REFUSAL)

    async def request_force_delete(self, session: Any, deployment: Any, environment: Any) -> None:
        raise AdmissionRefused(FORCE_DELETE_REFUSAL)


class SeamTestDriver:
    """Third driver exercising every driver-seam hook for one machine and one copy."""

    key: str = "seam-test"
    label: str = "Seam test"

    def __init__(self) -> None:
        self.environment_manager = SeamTestEnvironmentManager()
        self.deployment_manager = SeamTestDeploymentManager()

    async def probe(self, control_plane: Any) -> dict[str, Any]:
        return {
            "driver": self.key,
            "reconciled": True,
            "probed": True,
            "reason": None,
        }

    async def capabilities(self, environment: Any) -> CapabilityDocument:
        return CapabilityDocument.from_dict(
            {
                "driver": self.key,
                "deployment": {"fixed_replicas": True, "autoscaling": False},
                "topology": {
                    "multi_node": False,
                    "tensor_parallel": False,
                    "pipeline_parallel": False,
                },
                "routing": {"strategies": ["default"]},
                "artifacts": {"local_path": True, "faden_sync": True},
            }
        )


class SeamTestBareDriver:
    """Minimal driver with optional managers omitted (K3)."""

    key: str = "seam-test-bare"
    label: str = "Seam test bare"
    environment_manager = None
    deployment_manager = None

    async def probe(self, control_plane: Any) -> dict[str, Any]:
        return {
            "driver": self.key,
            "reconciled": False,
            "probed": False,
            "reason": "bare test driver",
        }

    async def capabilities(self, environment: Any) -> CapabilityDocument:
        return CapabilityDocument.from_dict(
            {
                "driver": self.key,
                "deployment": {"fixed_replicas": True, "autoscaling": False},
                "topology": {
                    "multi_node": False,
                    "tensor_parallel": False,
                    "pipeline_parallel": False,
                },
                "routing": {"strategies": ["default"]},
                "artifacts": {"local_path": False, "faden_sync": False},
            }
        )
