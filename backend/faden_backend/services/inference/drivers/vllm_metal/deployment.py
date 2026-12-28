"""Deployments on a standalone environment: one native engine per deployment.

The sequence (CONTRACTS.md § C1, agreed with B1 and C2):

start   ``start_native_worker`` with the number P+20000, then ``native_worker_status``
        until ready, then ``model_tls_route`` ensure P -> P+20000, then publish
        ``https://<machine>:P/v1``. To an agent from 0.3.1 on, P+20000 is the
        engine's number only (it serves on a Unix socket); before, its port on 127.0.0.1.
stop    ``model_tls_route`` remove, then ``stop_native_worker``, then STOPPED
        (or DELETED, which this manager sets itself: the reconciler purges the
        row only once the phase says the engine is gone).

Every command is carried across passes (``commands.NativeCommands``); a pass
never waits out a cold start.
"""

from __future__ import annotations

import hashlib
import logging
import re
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select

from faden_backend.db.dao.inference_dao import DeploymentDAO, EndpointDAO, EnvironmentNodeDAO
from faden_backend.db.models.inference import (
    DeploymentDesiredState,
    DeploymentPhase,
    EndpointStatus,
    EnvironmentStatus,
    InferenceDeployment,
    InferenceEnvironment,
)
from faden_backend.db.models.llm import LLMModel
from faden_backend.db.models.node_control import NodeCommandType
from faden_backend.services import machine_tls
from faden_backend.services.inference.bundles import RuntimeBundleManifest, default_bundle_registry
from faden_backend.services.inference.contracts import AdmissionRefused
from faden_backend.services.inference.driver_key import catalogue_driver
from faden_backend.services.inference.drivers.vllm_metal import metal_policy
from faden_backend.services.inference.drivers.vllm_metal.admission import KEY, memory_budget, node_refusal
from faden_backend.services.inference.drivers.vllm_metal.commands import NativeCommands
from faden_backend.services.llm.kinds import CHAT, deployment_kind
from faden_backend.services.nodes.this_host import dial_host, in_url
from faden_backend.services.provenance import watermark
from faden_backend.settings import settings

log = logging.getLogger(__name__)

DRIVER_KEY = KEY

#: Public ports handed out when a deployment names none. Below 12768 so that
#: the internal port (+20000) stays under the ephemeral range.
PUBLIC_PORT_RANGE = range(8100, 9000)

#: Restarts of an engine that died, per generation, before giving up; the
#: wait before each doubles from this (30 s, 60 s, 120 s).
MAX_RESTARTS = 3
RESTART_BACKOFF_SEC = 30

#: Refusals that the model's files cause, so a restart would meet the same one:
#: the agent's start check code, and the flag its status answer carries when the engine refused.
REFUSED_START_CODE = "model_code"
REFUSED_ENGINE_FLAG = "repository_code"
#: The flag of an engine the agent stopped for listening where it may not (an address other than
#: 127.0.0.1, or a port it may not use). Nothing about the model changes by starting it again.
STOPPED_FOR_LISTENER_FLAG = "network_listener"
#: The flag of an engine the agent stopped (or a start it refused) because the packet-filter rule for the
#: Fadenstack service account is not active. Starting it again does not change that: the rule has to be active.
PACKET_FILTER_FLAG = "packet_filter"
#: What the administrator reads when that happens. ``{machine}``: the Mac; ``{reason}``: the agent's own reason.
PACKET_FILTER_MESSAGE = (
    "The packet-filter rule for the Fadenstack service account on {machine} is not active: {reason}. "
    "The deployment stays stopped. Run `sudo faden-agent status` on that Mac. "
    'When it shows "Packet filter: active", start the deployment again.'
)
#: What the retired endpoint says when its deployment gave up.
GAVE_UP_ENDPOINT_MESSAGE = "deployment gave up: {message}"

#: How long a delete waits for its machine before an operator may force it.
FORCE_DELETE_AFTER_SEC = 300

#: How long a machine may take to fetch, verify and start (cold start ~100 s, Gate 0d).
START_TIMEOUT_SEC = 600
STOP_TIMEOUT_SEC = 120
ROUTE_TIMEOUT_SEC = 180


def start_timeout_s(model_bytes: int | None) -> int:
    """How long an engine may take to be ready: the agent's formula, ``max(300, 180 + 120 s/GiB)``, capped at an hour."""
    gib = (model_bytes or 0) / 2**30
    return int(min(3600, max(300, 180 + 120 * gib)))


def _native(deployment: InferenceDeployment) -> dict[str, Any]:
    """The driver's own record on the row, copied so a write is a real change."""
    observed = dict(deployment.observed_status_json or {})
    native = dict(observed.get("native") or {})
    native["commands"] = dict(native.get("commands") or {})
    return native


def _save_native(deployment: InferenceDeployment, native: dict[str, Any]) -> None:
    observed = dict(deployment.observed_status_json or {})
    observed["native"] = native
    deployment.observed_status_json = observed


def _runtime_has_watermark(bundle: RuntimeBundleManifest) -> bool:
    capabilities = getattr(bundle, "runtime_capabilities", None)
    return getattr(capabilities, "text_watermark", None) is True


#: A SHA-256 no known token has: the agent refuses whatever is presented.
_NOBODYS_DIGEST = "0" * 64


def _metrics_token(node: Any) -> dict[str, str]:
    """The digest of the token Prometheus presents to the Mac's metrics port, for an agent that asks for one.

    The agent never gets the token itself. One that does not know the field gets nothing new, so its start
    command stays the same. Without a token the port stays closed, never open to all (ASVS 5.0 V13.2.1).
    """
    port = (getattr(node, "capabilities_json", None) or {}).get("native_metrics")
    if not isinstance(port, dict) or port.get("token") is not True:
        return {}
    token = settings.native_metrics_token.strip()
    if not token:
        log.warning(
            "FADEN_BACKEND_NATIVE_METRICS_TOKEN is not set: %s gives no engine metrics.", node.agent_id or node.host,
        )
        return {"metrics_token_sha256": _NOBODYS_DIGEST}
    return {"metrics_token_sha256": hashlib.sha256(token.encode()).hexdigest()}


def _start_watermark(
    bundle: RuntimeBundleManifest, spec: dict[str, Any], engine: dict[str, Any], native: dict[str, Any], generation: int,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Fields for the start command and the separate record eligible for publication."""
    if not _runtime_has_watermark(bundle) or deployment_kind(spec) != CHAT:
        return {}, None
    keys = watermark.installed_keys()
    if keys is None:
        return {}, None
    previous = native.get("watermark") or {}
    pinned = previous.get("key_version") if previous.get("generation") == generation else None
    key = keys.pick(pinned)
    if key is None:
        return {}, None
    setting, record = watermark.split(engine, key)
    if setting is None or record is None:
        return {}, None
    native["watermark"] = {"generation": generation, "key_version": record["key_version"]}
    return watermark.payload_field(setting, key), record


class VllmMetalDeploymentManager:
    """``DeploymentOrchestrator`` for the standalone driver."""

    async def admit(
        self, session: Any, environment: InferenceEnvironment, spec: dict[str, Any],
        *, previous: dict[str, Any] | None = None,
    ) -> None:
        """Refuse a deployment that the machine cannot serve."""
        machines = await EnvironmentNodeDAO(session).machines(environment.id)
        if not machines:
            raise AdmissionRefused(
                f"{environment.name} has no machine yet. Add the Mac it should run on, then deploy."
            )
        node = machines[0]
        problem = node_refusal(node)
        if problem:
            raise AdmissionRefused(problem)
        scale = spec.get("scale") or {}
        replicas = scale.get("replicas") or 1
        if replicas != 1 or scale.get("autoscale"):
            raise AdmissionRefused("A standalone environment runs one copy of a model; set scale.replicas to 1.")
        memory = ((spec.get("resources") or {}).get("replica") or {}).get("memory")
        engine = (spec.get("engine") or {}).get("config") or {}
        extensions = spec.get("extensions") or {}
        extension = extensions[KEY] if KEY in extensions else None
        refused = metal_policy.check(engine) or metal_policy.check_extra_args(
            (extension or {}).get("extra_args"), engine,
        )
        if refused:
            raise AdmissionRefused(f"{node.agent_id or node.host} cannot run this: {refused}")
        try:
            memory_budget(node, memory, engine.get("gpu_memory_utilization"))
        except ValueError as exc:
            raise AdmissionRefused(str(exc)) from exc
        if await DeploymentDAO(session).list_all(environment_id=environment.id):
            raise AdmissionRefused(
                f"{environment.name} already serves a model. A Mac runs one model at a time: "
                "delete that deployment first."
            )

    async def request_force_delete(
        self, session: Any, deployment: InferenceDeployment, environment: InferenceEnvironment,
    ) -> None:
        """Record a force request after the delete has waited or its machine is offline."""
        if deployment.desired_state != DeploymentDesiredState.DELETED.value:
            raise AdmissionRefused("Delete it first; force only finishes a delete its machine has not answered.")
        native = dict((deployment.observed_status_json or {}).get("native") or {})
        machines = await EnvironmentNodeDAO(session).machines(environment.id)
        offline = any(str(m.status) == "offline" for m in machines)
        since = native.get("deleting_since")
        waited = (
            (datetime.now(tz=UTC) - datetime.fromisoformat(since)).total_seconds() if since else 0.0
        )
        if not offline and waited < FORCE_DELETE_AFTER_SEC:
            raise AdmissionRefused(
                f"The delete is still waiting for its machine ({int(waited)} s of {FORCE_DELETE_AFTER_SEC} s). "
                "Force it once the machine is offline or the wait is over."
            )
        native["force_delete"] = True
        _save_native(deployment, native)

    async def reconcile_deployment(
        self,
        session: Any,
        deployment: InferenceDeployment,
        *,
        node_control: Any = None,
    ) -> None:
        """Drive *deployment* one step toward its desired state (no commit)."""
        if node_control is None:
            self._observe(
                deployment, DeploymentPhase.PENDING,
                "node control service unavailable; no live action taken",
                observed={"reason": "no node control"}, mark_observed=False,
            )
            return

        native = _native(deployment)
        commands = NativeCommands(node_control, native["commands"], owner=f"deployment:{deployment.id}")
        try:
            if deployment.desired_state in (DeploymentDesiredState.STOPPED.value, DeploymentDesiredState.DELETED.value):
                await self._reconcile_absent(session, deployment, native, commands)
            else:
                await self._reconcile_active(session, deployment, native, commands)
        finally:
            _save_native(deployment, native)

    # ------------------------------------------------------------------
    # Active
    # ------------------------------------------------------------------

    async def _reconcile_active(
        self, session: Any, deployment: InferenceDeployment, native: dict[str, Any], commands: NativeCommands,
    ) -> None:
        environment = await session.get(InferenceEnvironment, deployment.environment_id)
        if environment is None:
            await self._give_up(session, deployment, "environment not found")
            return
        machines = await EnvironmentNodeDAO(session).machines(environment.id)
        if len(machines) != 1:
            self._observe(
                deployment, DeploymentPhase.PENDING,
                f"Waiting for {environment.name} to have its one machine.",
                observed={"reason": "no machine"}, mark_observed=False,
            )
            return
        node = machines[0]
        problem = node_refusal(node)
        if problem:
            await self._give_up(session, deployment, problem)
            return
        spec = dict(deployment.spec_json or {})
        try:
            engine = dict((spec.get("engine") or {}).get("config") or {})
            refused = metal_policy.check(engine) or metal_policy.check_extra_args(
                ((spec.get("extensions") or {}).get(KEY) or {}).get("extra_args"), engine,
            )
            if refused:
                raise ValueError(refused)
            fields = metal_policy.start_fields(engine)
            # A share once admitted stays for its generation on its Mac: checking again, against a
            # memory budget that has shrunk since, would restart or retire a model that is serving.
            generation = int(deployment.generation or 0)
            admitted_for = {"generation": generation, "node_id": str(node.id)}
            admitted = native.get("memory") or {}
            budget = admitted if admitted_for.items() <= admitted.items() else memory_budget(
                node, (((spec.get("resources") or {}).get("replica") or {}).get("memory")),
                fields["gpu_memory_utilization"],
            )
        except ValueError as exc:
            await self._give_up(session, deployment, str(exc))
            return
        bundle = default_bundle_registry.resolve_for_node(
            node, driver=catalogue_driver(DRIVER_KEY), environment=environment,
        )
        if bundle is None or bundle.native is None:
            await self._give_up(session, deployment, f"No certified native runtime for {node.agent_id or node.host}.")
            return
        if str(environment.desired_state) == "running":
            native.pop("parked", None)  # it may start again
        else:
            # Its environment was stopped: the engine goes too (route first,
            # as on a stop), and the model waits to start again with it.
            await self._reconcile_absent(
                session, deployment, native, commands,
                done=(
                    DeploymentPhase.PENDING,
                    f"Waiting for its environment: {environment.name} is stopped. The model starts again with it.",
                ),
            )
            return
        env_status = str(getattr(environment.status, "value", environment.status))
        if env_status == EnvironmentStatus.DEGRADED.value and deployment.phase in (
            DeploymentPhase.RUNNING.value, DeploymentPhase.DEGRADED.value,
        ):
            # Its machine dropped off: it may well still be serving, but nothing
            # can be checked or changed until it is back.
            self._observe(
                deployment, DeploymentPhase.DEGRADED,
                environment.status_message or f"{environment.name} is degraded.",
                observed={"reason": "environment degraded"}, mark_observed=False,
            )
            return
        if env_status != EnvironmentStatus.READY.value:
            self._observe(
                deployment, DeploymentPhase.PENDING,
                f"Waiting for {environment.name}: its runtime is not ready on {node.agent_id or node.host}.",
                observed={"reason": "environment not ready"}, mark_observed=False,
            )
            return

        model = await session.get(LLMModel, deployment.model_id)
        if model is None:
            await self._give_up(session, deployment, "model not found")
            return
        snapshot = await self._snapshot_path(session, deployment, environment, node, model, commands, spec)
        if snapshot is None:
            return

        public_port = native.get("public_port") or await self._public_port(session, deployment, spec)
        native["public_port"] = public_port
        internal_port = machine_tls.internal_port(public_port)
        served_name = self._served_name(model, spec)
        start_payload = {
            "deployment_id": str(deployment.id),
            "generation": int(deployment.generation or 0),
            "bundle_id": bundle.bundle_id,
            "layer_digest": bundle.native.layer_digest,
            "model": {
                "id": str(model.id),
                "name": served_name,
                "hf_repo_id": getattr(model, "hf_repo_id", None),
                "revision": getattr(model, "hf_revision", None),
                "snapshot_path": snapshot,
            },
            "served_model_name": served_name,
            "host": "127.0.0.1",
            "port": internal_port,
            "gpu_memory_utilization": budget["gpu_memory_utilization"],
            "max_model_len": fields["max_model_len"],
            "extra_args": [
                *fields["extra_args"],
                *(((spec.get("extensions") or {}).get(KEY) or {}).get("extra_args") or []),
            ],
            # Optional: an older agent ignores it and keeps its own formula.
            "start_timeout_s": start_timeout_s(getattr(model, "size_bytes", None)),
            "env": dict(((spec.get("extensions") or {}).get(KEY) or {}).get("env") or {}),
        }
        native["memory"] = {**budget, **admitted_for}

        if await self._held_back(session, deployment, native, node):
            return
        watermark_field, watermark_record = _start_watermark(bundle, spec, engine, native, start_payload["generation"])
        start_payload.update(watermark_field)
        start_payload.update(_metrics_token(node))
        start = await commands.step(
            "start", node_id=node.id, command_type=NodeCommandType.START_NATIVE_WORKER.value,
            payload=start_payload, timeout_sec=START_TIMEOUT_SEC,
        )
        echo = (start.result or {}).get("watermark_key_version")
        published_watermark = None
        if start.done and watermark_record is not None and type(echo) is int and echo == watermark_record["key_version"]:
            published_watermark = {**watermark_record, "tokenizer": model.hf_repo_id}
        await self._clear_unconfirmed_watermark(session, deployment, published_watermark)

        if start.failed:
            await self._engine_down(
                session, deployment, native, commands, node, f"did not start: {start.error}",
                refused=start.error_code == REFUSED_START_CODE,
                listener=start.error_code == STOPPED_FOR_LISTENER_FLAG,
                packet_filter=start.error_code == PACKET_FILTER_FLAG,
            )
            return
        if not start.done:
            self._observe(
                deployment, DeploymentPhase.APPLYING, f"Starting the engine on {node.agent_id or node.host}.",
                observed={"reason": "starting"}, mark_observed=False, total=1,
            )
            return

        status = await commands.ask(
            node_id=node.id, command_type=NodeCommandType.NATIVE_WORKER_STATUS.value,
            payload={"deployment_id": str(deployment.id)},
        )
        state = str((status or {}).get("state") or "unknown")
        native["worker"] = status
        if state in ("failed", "stopped"):
            # Gone: started again after a back-off, a few times at most.
            if published_watermark is not None:
                await self._clear_unconfirmed_watermark(session, deployment, None)
            await self._engine_down(
                session, deployment, native, commands, node,
                f"{state}: {(status or {}).get('last_error') or 'no reason given'}",
                refused=(status or {}).get("refused") == REFUSED_ENGINE_FLAG,
                listener=(status or {}).get("refused") == STOPPED_FOR_LISTENER_FLAG,
                packet_filter=(status or {}).get("refused") == PACKET_FILTER_FLAG,
                outside_process=bool((status or {}).get("outside_process")),
            )
            return
        if state != "ready":
            phase = DeploymentPhase.DEGRADED if deployment.phase == DeploymentPhase.RUNNING.value else DeploymentPhase.APPLYING
            self._observe(
                deployment, phase,
                "Loading the model." if state == "starting" else f"The machine did not say how the engine is ({state}).",
                observed={"reason": state}, mark_observed=False, total=1,
            )
            return

        route = await commands.step(
            "route", node_id=node.id, command_type=NodeCommandType.MODEL_TLS_ROUTE.value,
            payload={
                "action": "ensure", "public_port": public_port, "internal_port": internal_port,
                "owner": str(deployment.id), "generation": int(deployment.generation or 0),
            },
            timeout_sec=ROUTE_TIMEOUT_SEC,
        )
        if route.failed:
            commands.forget("route")
            await self._give_up(session, deployment, f"The machine's model-TLS proxy did not take port {public_port}: {route.error}")
            return
        if not route.done:
            self._observe(
                deployment, DeploymentPhase.APPLYING, f"Opening port {public_port} on {node.agent_id or node.host}.",
                observed={"reason": "routing"}, mark_observed=False, total=1,
            )
            return

        native.pop("restarts", None)  # it serves: the count starts over
        # The gateway dials from a container; people read the machine's own address.
        base = f"https://{in_url(dial_host(node))}:{public_port}"
        await self._publish(session, deployment, base, spec, served_name, watermark_record=published_watermark)
        self._observe(
            deployment, DeploymentPhase.RUNNING, f"Serving on https://{node.host}:{public_port}/v1",
            observed={"reason": "ready", "base_url": f"{base}/v1"}, ready=1, total=1,
        )

    # ------------------------------------------------------------------
    # Restarts: back off, then give up until someone asks again
    # ------------------------------------------------------------------

    async def _engine_down(
        self, session: Any, deployment: InferenceDeployment, native: dict[str, Any], commands: NativeCommands,
        node: Any, reason: str, *, refused: bool = False, listener: bool = False, packet_filter: bool = False,
        outside_process: bool = False,
    ) -> None:
        """The engine is gone: schedule a restart after a back-off, or give up after the last attempt.

        A *refused* one (the model's files ask to run their own code) gives up at once:
        the files stay the same, so another start would meet the same refusal.
        So does one the agent stopped for listening where it may not (*listener*): the agent said what it
        found, and a start by itself would only be stopped again. FAILED parks the deployment (DEGRADED would
        keep it in the reconciler's queue, which starts it); the administrator starts it again.
        The same holds for a stop for the packet-filter rule (*packet_filter*): it ends when the rule is active.
        """
        commands.forget("start")
        commands.forget("route")
        generation = int(deployment.generation or 0)
        restarts = dict(native.get("restarts") or {})
        if restarts.get("generation") != generation:
            restarts = {"generation": generation, "count": 0}
        restarts["count"] = int(restarts.get("count") or 0) + 1
        restarts["last_error"] = reason
        if refused:
            restarts["refused"] = True
        if listener:
            restarts["listener"] = True
        if outside_process:
            restarts["outside_process"] = True  # the agent's status named a process of the account that is not the engine
        if packet_filter:
            restarts["packet_filter"] = True
        if refused or listener or packet_filter or restarts["count"] > MAX_RESTARTS:
            restarts["gave_up"] = True
            restarts.pop("next_at", None)
            native["restarts"] = restarts
            # A start that timed out may still come up later: take down whatever
            # the machine has for it, so nothing is left running unrouted.
            await self._send_teardown(deployment, native, commands, node)
            await self._give_up(session, deployment, self._gave_up_message(restarts, node), mark_observed=True)
            return
        delay = RESTART_BACKOFF_SEC * 2 ** (restarts["count"] - 1)
        restarts["next_at"] = (datetime.now(tz=UTC) + timedelta(seconds=delay)).isoformat()
        native["restarts"] = restarts
        # DEGRADED keeps it in the reconciler's queue; FAILED would park it.
        self._observe(
            deployment, DeploymentPhase.DEGRADED,
            f"The engine {reason}. Starting it again in {delay} s "
            f"(attempt {restarts['count'] + 1} of {MAX_RESTARTS + 1}).",
            observed={"reason": "restarting", "restarts": restarts}, mark_observed=False, ready=0, total=1,
        )

    async def _send_teardown(
        self, deployment: InferenceDeployment, native: dict[str, Any], commands: NativeCommands, node: Any,
    ) -> None:
        """Send route remove and stop once, without waiting: best effort on giving up."""
        public_port = native.get("public_port")
        if public_port:
            await commands.step(
                "giveup_unroute", node_id=node.id, command_type=NodeCommandType.MODEL_TLS_ROUTE.value,
                payload={
                    "action": "remove", "public_port": int(public_port),
                    "owner": str(deployment.id), "generation": int(deployment.generation or 0),
                },
                timeout_sec=ROUTE_TIMEOUT_SEC, wait_sec=0,
            )
        await commands.step(
            "giveup_stop", node_id=node.id, command_type=NodeCommandType.STOP_NATIVE_WORKER.value,
            payload={"deployment_id": str(deployment.id), "grace_s": 30},
            timeout_sec=STOP_TIMEOUT_SEC, wait_sec=0,
        )

    async def _held_back(
        self, session: Any, deployment: InferenceDeployment, native: dict[str, Any], node: Any,
    ) -> bool:
        """Whether this pass must not start the engine: waiting out a back-off, or given up."""
        restarts = native.get("restarts") or {}
        if restarts.get("generation") != int(deployment.generation or 0):
            native.pop("restarts", None)  # a new generation: a fresh start
            native["commands"].pop("giveup_unroute", None)
            native["commands"].pop("giveup_stop", None)
            return False
        if restarts.get("gave_up"):
            if (deployment.observed_generation or 0) < (deployment.generation or 0):
                # Giving up stamped the generation observed; it lags again only
                # because an operator asked for another try (request_reconcile).
                native.pop("restarts", None)
                native["commands"].pop("giveup_unroute", None)
                native["commands"].pop("giveup_stop", None)
                return False
            await self._give_up(session, deployment, self._gave_up_message(restarts, node), mark_observed=True)
            return True
        next_at = restarts.get("next_at")
        if next_at and datetime.now(tz=UTC) < datetime.fromisoformat(next_at):
            left = int((datetime.fromisoformat(next_at) - datetime.now(tz=UTC)).total_seconds()) + 1
            self._observe(
                deployment, DeploymentPhase.DEGRADED,
                f"The engine {restarts.get('last_error')}. Starting it again in {left} s "
                f"(attempt {int(restarts.get('count') or 0) + 1} of {MAX_RESTARTS + 1}).",
                observed={"reason": "restarting", "restarts": restarts}, mark_observed=False, ready=0, total=1,
            )
            return True
        return False

    @staticmethod
    def _gave_up_message(restarts: dict[str, Any], node: Any = None) -> str:
        if restarts.get("packet_filter"):
            said = str(restarts.get("last_error") or "")
            found = re.search(r"packet-filter rule[^()]*not active \((.*)\)", said)
            if found:
                said = found.group(1)
            else:
                for prefix in ("did not start: ", "failed: ", "stopped: ", "stopped by the agent: "):
                    said = said.removeprefix(prefix)
            machine = (getattr(node, "agent_id", None) or getattr(node, "host", None)) if node is not None else None
            return PACKET_FILTER_MESSAGE.format(machine=machine or "the machine", reason=said.strip().rstrip(". ") or "no reason given")
        if restarts.get("listener"):
            said = str(restarts.get("last_error") or "")
            for prefix in ("did not start: ", "failed: ", "stopped: "):
                said = said.removeprefix(prefix)
            said = said.rstrip(". ")
            ends = "End that process before you start the deployment again."
            if restarts.get("outside_process") or "another process of this account" in said:
                # A stop for another process; an older agent sends no field, so its sentence is the fallback.
                return f"{said[:1].upper()}{said[1:]}. Not starting it again. {ends}"
            if "End that process" in said:  # the agent's sentence already says what to do
                said = said.replace(" End that process before starting the deployment again", "").rstrip(". ")
                return f"{said[:1].upper()}{said[1:]}. Not starting it again. {ends}"
            return (
                f"{said[:1].upper()}{said[1:]}. Not starting it again. "
                "Check the model and the runtime before you start the deployment again."
            )
        if restarts.get("refused"):
            return (
                f"The engine {restarts.get('last_error')}. Not starting it again: the model's files ask to run "
                "their own code, which is not allowed here, and another start would meet the same refusal. "
                "Change the model or the deployment."
            )
        return (
            f"The engine stopped {restarts.get('count')} times; the last time it "
            f"{restarts.get('last_error')}. Not starting it again: fix the cause, then reconcile "
            "or change the deployment."
        )

    async def _snapshot_path(
        self, session: Any, deployment: InferenceDeployment, environment: Any, node: Any,
        model: Any, commands: NativeCommands, spec: dict[str, Any],
    ) -> str | None:
        """Where the model's files are on the machine, or ``None`` after recording why not yet."""
        artifacts = spec.get("artifacts") or {}
        if artifacts.get("source") == "local_path" and artifacts.get("root_path"):
            return str(artifacts["root_path"])
        from faden_backend.services.inference.artifacts import ModelArtifactCoordinator  # noqa: PLC0415

        coordinator = ModelArtifactCoordinator(session, gateway=commands._gateway)  # noqa: SLF001
        readiness = await coordinator.evaluate(model=model, environment=environment)
        if not readiness.all_ready:
            readiness = await coordinator.ensure(model=model, environment=environment, fetch_to_server=True)
        if readiness.all_ready and readiness.root_paths.get(str(node.id)):
            return readiness.root_paths[str(node.id)]
        if readiness.blockers:
            await self._give_up(session, deployment, "The model cannot be copied to the machine: " + "; ".join(readiness.blockers))
            return None
        self._observe(
            deployment, DeploymentPhase.PREPARING,
            readiness.waiting_on or f"Copying the model to {node.agent_id or node.host}.",
            observed={"reason": "preparing_artifacts"}, mark_observed=False,
        )
        return None

    async def _public_port(self, session: Any, deployment: InferenceDeployment, spec: dict[str, Any]) -> int:
        """The deployment's own port, else the first one no other deployment of its environment holds."""
        wanted = (spec.get("service") or {}).get("port")
        if wanted:
            machine_tls.internal_port(int(wanted))  # refuses a port too high to proxy
            return int(wanted)
        rows = await session.execute(
            select(InferenceDeployment).where(
                InferenceDeployment.environment_id == deployment.environment_id,
                InferenceDeployment.id != deployment.id,
            )
        )
        taken: set[int] = set()
        for other in rows.scalars():
            port = ((other.observed_status_json or {}).get("native") or {}).get("public_port")
            port = port or ((other.spec_json or {}).get("service") or {}).get("port")
            if port:
                taken.add(int(port))
        return next(p for p in PUBLIC_PORT_RANGE if p not in taken)

    @staticmethod
    def _served_name(model: Any, spec: dict[str, Any]) -> str:
        from faden_backend.services.inference.drivers.ray.compiler import _sanitize_model_id  # noqa: PLC0415

        return _sanitize_model_id(getattr(model, "display_name", None), getattr(model, "hf_repo_id", None))

    async def _clear_unconfirmed_watermark(
        self, session: Any, deployment: InferenceDeployment, confirmed: dict[str, Any] | None,
    ) -> None:
        dao = EndpointDAO(session)
        for endpoint in await dao.list_for_deployment(deployment.id):
            if endpoint.name != "openai":
                continue
            published = endpoint.published_json or {}
            record = published.get("watermark")
            if record is not None and record != confirmed:
                await dao.update(endpoint.id, published={**published, "watermark": None})
            return

    async def _publish(
        self, session: Any, deployment: InferenceDeployment, base: str, spec: dict[str, Any], served_name: str,
        *, watermark_record: dict[str, Any] | None,
    ) -> None:
        path = str((spec.get("service") or {}).get("path") or "/v1")
        dao = EndpointDAO(session)
        existing = next((e for e in await dao.list_for_deployment(deployment.id) if e.name == "openai"), None)
        if existing is None:
            await dao.create(deployment.id, name="openai", address=base, path=path, status=EndpointStatus.PUBLISHED)
            existing = next(e for e in await dao.list_for_deployment(deployment.id) if e.name == "openai")
        await dao.update(
            existing.id,
            address=base,
            status=EndpointStatus.PUBLISHED,
            status_message="running natively (1 ready)",
            published={
                "driver": DRIVER_KEY,
                "model": served_name,
                "ready_replicas": 1,
                "path": path,
                "base_url": f"{base}{path}",
                "machine_tls": True,
                "model_tls_pending": False,
                "watermark": watermark_record,
            },
        )

    # ------------------------------------------------------------------
    # Absent (stop / delete)
    # ------------------------------------------------------------------

    async def _reconcile_absent(
        self, session: Any, deployment: InferenceDeployment, native: dict[str, Any], commands: NativeCommands,
        *, done: tuple[DeploymentPhase, str] | None = None,
    ) -> None:
        """Take the engine down: route removed, then the engine stopped, then *done* (default: STOPPED/DELETED)."""
        deleting = done is None and deployment.desired_state == DeploymentDesiredState.DELETED.value
        done_phase, done_message = done or (
            (DeploymentPhase.DELETED, "Deleted.") if deleting else (DeploymentPhase.STOPPED, "Stopped.")
        )
        machines = await EnvironmentNodeDAO(session).machines(deployment.environment_id)
        if deleting:
            native.setdefault("deleting_since", datetime.now(tz=UTC).isoformat())
            if native.get("force_delete") and machines:
                # The operator finished a delete its machine could not answer:
                # the row goes now, and the machine is cleaned up when it is
                # back (VllmMetalEnvironmentManager, ``cleanup``).
                await self._leave_cleanup(session, deployment, native, machines[0])
                await self._retire(session, deployment.id)
                self._observe(
                    deployment, DeploymentPhase.DELETED,
                    f"Deleted. Cleanup pending on {machines[0].agent_id or machines[0].host}.",
                    observed={"reason": "force deleted"}, ready=0,
                )
                return
        # ``parked``: taken down for a stopped environment, port kept for the
        # restart. Nothing runs, so nothing is sent again pass after pass.
        started = not native.get("parked") and (
            bool(native["commands"].get("start")) or bool(native.get("public_port"))
        )
        if not machines or not started:
            # Nothing was started (or the machine left): nothing to take down.
            await self._retire(session, deployment.id)
            message = done_message if done else "Nothing runs for it."
            self._observe(deployment, done_phase, message, observed={"reason": "absent"}, ready=0)
            return
        node = machines[0]
        public_port = native.get("public_port")
        if public_port:
            route = await commands.step(
                "unroute", node_id=node.id, command_type=NodeCommandType.MODEL_TLS_ROUTE.value,
                payload={
                    "action": "remove", "public_port": int(public_port),
                    "owner": str(deployment.id), "generation": int(deployment.generation or 0),
                },
                timeout_sec=ROUTE_TIMEOUT_SEC,
            )
            if not route.done and not route.failed:
                self._observe(
                    deployment, DeploymentPhase.STOPPING, f"Closing port {public_port}.",
                    observed={"reason": "unrouting"}, mark_observed=False,
                )
                return
            if route.failed:
                log.warning("Deployment %s: removing route %s failed: %s", deployment.id, public_port, route.error)
        stop = await commands.step(
            "stop", node_id=node.id, command_type=NodeCommandType.STOP_NATIVE_WORKER.value,
            payload={"deployment_id": str(deployment.id), "grace_s": 30},
            timeout_sec=STOP_TIMEOUT_SEC,
        )
        if stop.failed:
            commands.forget("stop")
            self._observe(
                deployment, DeploymentPhase.STOPPING, f"The engine did not stop: {stop.error}. Trying again.",
                observed={"reason": "stop failed"}, mark_observed=False,
            )
            return
        if not stop.done:
            self._observe(
                deployment, DeploymentPhase.STOPPING, "Stopping the engine.",
                observed={"reason": "stopping"}, mark_observed=False,
            )
            return
        await self._retire(session, deployment.id)
        for step in ("start", "route", "unroute", "stop"):
            commands.forget(step)
        if not deleting and done is None:
            native.pop("public_port", None)
        if done is not None:
            native["parked"] = True
        self._observe(
            deployment, done_phase, done_message,
            observed={"reason": done_phase.value}, ready=0,
        )

    async def _leave_cleanup(
        self, session: Any, deployment: InferenceDeployment, native: dict[str, Any], node: Any,
    ) -> None:
        """Record on the environment what its machine must still take down for *deployment*."""
        environment = await session.get(InferenceEnvironment, deployment.environment_id)
        if environment is None:
            return
        observed = dict(environment.observed_status_json or {})
        env_native = dict(observed.get("native") or {})
        cleanup = dict(env_native.get("cleanup") or {})
        cleanup[str(deployment.id)] = {
            "node_id": str(node.id),
            "deployment_name": deployment.name,
            "public_port": native.get("public_port"),
            "since": datetime.now(tz=UTC).isoformat(),
            "commands": {},
        }
        env_native["cleanup"] = cleanup
        observed["native"] = env_native
        environment.observed_status_json = observed
        # The environment's next pass does the clean-up (or says it waits).
        if (environment.observed_generation or 0) >= (environment.generation or 0):
            environment.observed_generation = (environment.generation or 0) - 1

    async def _retire(
        self, session: Any, deployment_id: uuid.UUID, *, message: str = "deployment converged to deleted/stopped",
    ) -> None:
        dao = EndpointDAO(session)
        for endpoint in await dao.list_for_deployment(deployment_id):
            await dao.update(endpoint.id, status=EndpointStatus.RETIRED, status_message=message)

    # ------------------------------------------------------------------
    # Observation
    # ------------------------------------------------------------------

    async def _give_up(
        self, session: Any, deployment: InferenceDeployment, message: str, *, mark_observed: bool = True,
    ) -> None:
        """FAILED, in one pass and one transaction: no ready replica, every endpoint retired, the message kept.

        The gateway sync routes a deployment while its endpoint is published and it has a ready replica,
        whatever its phase; a deployment that gave up must be neither.
        """
        await self._retire(session, deployment.id, message=GAVE_UP_ENDPOINT_MESSAGE.format(message=message))
        self._observe(
            deployment, DeploymentPhase.FAILED, message, observed={"reason": message},
            mark_observed=mark_observed, ready=0,
        )

    @staticmethod
    def _observe(
        deployment: InferenceDeployment,
        phase: DeploymentPhase,
        message: str,
        *,
        observed: dict[str, Any] | None = None,
        mark_observed: bool = True,
        ready: int | None = None,
        total: int | None = None,
    ) -> None:
        """Record the pass on the row (attribute mutation only; the caller commits)."""
        status = dict(deployment.observed_status_json or {})
        payload = dict(observed or {})
        payload.setdefault("driver", DRIVER_KEY)
        payload.setdefault("reconciled", phase not in (DeploymentPhase.PENDING,))
        status["observation"] = payload
        deployment.observed_status_json = status
        if mark_observed:
            deployment.observed_generation = deployment.generation
        deployment.phase = phase.value
        deployment.phase_message = message
        if ready is not None:
            deployment.ready_replicas = ready
        if total is not None:
            deployment.total_replicas = total
