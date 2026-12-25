"""The driver for a Mac running vLLM Metal."""

from __future__ import annotations

import re
from typing import Any

from faden_backend.services.inference.capabilities import CapabilityDocument
from faden_backend.services.inference.drivers.vllm_metal.admission import KEY
from faden_backend.services.inference.drivers.vllm_metal.environment_per_machine import (
    create_environment_per_machine,
)
from faden_backend.services.inference.drivers.vllm_metal.metrics import (
    VllmMetalMetricsDeploymentManager,
    VllmMetalMetricsEnvironmentManager,
)
from faden_backend.services.inference.observability import LogPage, LogSource


# The agent's own cap on one ``native_worker_logs`` read (``worker.read_logs``).
_AGENT_LOG_LIMIT = 2000
# Fetch this many times *tail* so that dropping probe noise still leaves *tail* real lines.
_OVER_FETCH = 4
# uvicorn access lines for the Prometheus scrape and the readiness/health probes, every 15 s or so.
# Mirrored by `_PROBE_ACCESS` in agent/faden_agent/native/worker.py (newer agents pre-filter); keep in sync.
# Only a *successful* GET is noise; a 4xx/5xx on these paths means the engine is unwell and is kept.
_PROBE_ACCESS = re.compile(r'"GET /(?:metrics|health)(?:\?\S*)? HTTP/\d(?:\.\d)?" [23]\d\d\b')


def _is_probe_noise(line: str) -> bool:
    return bool(_PROBE_ACCESS.search(line))


class VllmMetalDriver:
    """One machine, a native engine per deployment, no Ray (``InferenceDriver``).

    Constructed with no arguments by the registry; the reconciler hands in the
    session and node control at call time.
    """

    key: str = KEY
    label: str = "Mac (vLLM Metal)"
    forms_cluster: bool = False  # each Mac serves on its own
    entry_points = {"environment_per_machine": create_environment_per_machine}

    def __init__(self) -> None:
        self.environment_manager = VllmMetalMetricsEnvironmentManager()
        self.deployment_manager = VllmMetalMetricsDeploymentManager()

    async def probe(self, control_plane: Any) -> dict:
        """A standalone control plane has no service of its own to reach."""
        return {"driver": self.key, "reachable": True, "detail": "no control service: each machine is its own"}

    async def capabilities(self, environment: Any) -> CapabilityDocument:
        """What a standalone environment offers: one copy, on one machine, no Ray features."""
        return CapabilityDocument.from_dict({
            "driver": self.key,
            "deployment": {"fixed_replicas": True, "autoscaling": False},
            "topology": {"multi_node": False, "tensor_parallel": False, "pipeline_parallel": False},
            "routing": {"strategies": ["default"]},
            "artifacts": {"local_path": True, "faden_sync": True},
        })

    async def logs(
        self,
        session: Any,
        deployment: Any,
        *,
        source: LogSource,
        node_id: str | None = None,
        replica_id: str | None = None,
        tail: int = 200,
        since: str | None = None,
        cursor: str | None = None,
        node_control: object | None = None,
    ) -> LogPage:
        """The engine's log, read from its machine (``native_worker_logs``)."""
        from faden_backend.db.dao.inference_dao import EnvironmentNodeDAO  # noqa: PLC0415
        from faden_backend.db.models.node_control import NodeCommandType  # noqa: PLC0415
        from faden_backend.services.inference.drivers.vllm_metal.commands import NativeCommands  # noqa: PLC0415
        from faden_backend.services.inference.observability import LogLine  # noqa: PLC0415

        machines = await EnvironmentNodeDAO(session).machines(deployment.environment_id)
        if not machines or node_control is None:
            return LogPage(source=source, detail="No machine to read the engine's log from.")
        node = machines[0]
        answer = await NativeCommands(node_control, {}, owner=f"deployment:{deployment.id}").ask(
            node_id=node.id,
            command_type=NodeCommandType.NATIVE_WORKER_LOGS.value,
            payload={"deployment_id": str(deployment.id), "tail": min(max(int(tail), 1) * _OVER_FETCH, _AGENT_LOG_LIMIT), "cursor": cursor},
        )
        if answer is None:
            return LogPage(source=source, node_id=str(node.id), detail="The machine did not answer in time.")
        if answer.get("ok") is False:
            return LogPage(source=source, node_id=str(node.id),
                           detail=f"The machine could not read the engine's log: {answer.get('error') or 'unknown error'}")
        lines = [
            LogLine(message=str(line), host=node.host, source="engine")
            for line in [str(raw) for raw in (answer.get("lines") or [])
                         if not _is_probe_noise(str(raw))][-max(int(tail), 1):]
        ]
        return LogPage(source=source, node_id=str(node.id), lines=lines, next_cursor=answer.get("cursor"))

    async def deployment_metrics(self, session: Any, deployment: Any, **_: Any) -> Any:
        """The deployment's scrape target (the Mac's metrics port) and state, as the Ray driver's shape."""
        from faden_backend.services.inference.drivers.vllm_metal import metrics  # noqa: PLC0415

        return await metrics.deployment_metrics(session, deployment)

    async def environment_metrics(self, session: Any, environment: Any, **_: Any) -> Any:
        from faden_backend.services.inference.drivers.vllm_metal import metrics  # noqa: PLC0415

        return await metrics.environment_metrics(session, environment)
