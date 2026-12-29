"""Node command dispatcher."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from faden_agent.command_order import CommandOrder
from faden_agent.event_buffer import EventBuffer
from faden_agent.models import NodeCommandType
from faden_agent.policy_guard import PolicyGuard, PolicyViolationError
from faden_agent.ray.manager import RayManager
from faden_agent.runtime_manager import RuntimeManager, RuntimeManagerError
from faden_agent.state_store import StateStore
from faden_agent import system_updater

ProgressEmitter = Callable[[dict[str, Any]], Awaitable[None]]

log = logging.getLogger(__name__)


#: Result keys that hold secrets for the backend alone.
SECRET_RESULT_KEYS = frozenset({"cluster_token"})


_NATIVE_COMMANDS = frozenset({
    NodeCommandType.STAGE_NATIVE_RUNTIME.value,
    NodeCommandType.NATIVE_RUNTIME_STATUS.value,
    NodeCommandType.START_NATIVE_WORKER.value,
    NodeCommandType.NATIVE_WORKER_STATUS.value,
    NodeCommandType.STOP_NATIVE_WORKER.value,
    NodeCommandType.NATIVE_WORKER_LOGS.value,
})


def synced_profile(payload: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
    """The profile and its revision from a ``sync_node_profile`` payload.

    The server sends ``{"profile": {...} or None, "revision": "..."}``; None unassigns. A 0.7.4 server
    sent the profile itself as the payload, on assign only: that shape is read as the profile, with no
    revision. The revision is opaque here: the agent confirms it in its answer and never orders by it.
    It is not kept in the state file, which stays readable by 0.2.12 (test_compat_0_2_12.py).
    """
    if "profile" in payload:
        profile = payload.get("profile")
    elif "id" in payload and "update_config" in payload:
        profile = payload
    else:
        profile = None
    revision = payload.get("revision")
    return (
        profile if isinstance(profile, dict) else None,
        revision if isinstance(revision, str) and revision else None,
    )


def _without_secrets(normalized: dict[str, Any]) -> dict[str, Any]:
    result = normalized.get("result")
    if not isinstance(result, dict) or not SECRET_RESULT_KEYS & result.keys():
        return normalized
    return {**normalized, "result": {k: v for k, v in result.items() if k not in SECRET_RESULT_KEYS}}


class CommandDispatcher:
    """Dispatch backend commands to local handlers."""

    def __init__(
        self,
        *,
        state_store: StateStore,
        runtime_manager: RuntimeManager,
        policy_guard: PolicyGuard,
        events: EventBuffer,
        on_refresh_inventory: Callable[[], None] | None = None,
        ray_manager: RayManager | None = None,
        native_manager: Any = None,
        page_cache: Any = None,
    ) -> None:
        self._state = state_store
        self._runtime = runtime_manager
        self._guard = policy_guard
        self._events = events
        self._on_refresh_inventory = on_refresh_inventory
        self._ray = ray_manager
        #: ``native.manager.NativeRuntimeManager`` on a Mac; ``None`` elsewhere.
        self._native = native_manager
        #: ``page_cache.PageCacheRelease``: lets go of model files' page cache
        #: before a model starts where the accelerator shares system memory.
        self._page_cache = page_cache
        # command_id -> running task.  The backend re-dispatches in-flight
        # commands on reconnect (E); the stream connection must never run
        # the same deploy twice concurrently (two ``docker run`` = two
        # containers, or a second restart mid-flight).
        self._inflight: dict[str, asyncio.Task[dict[str, Any]]] = {}
        #: Which commands may run beside which (command_order.py): they run
        #: beside the connection's reading now, not inside it.
        self._order = CommandOrder()

    async def _release_page_cache(self, what: str) -> None:
        if self._page_cache is not None:
            await self._page_cache.before_start(what)

    async def handle(self, command: dict[str, Any], emit_progress: ProgressEmitter) -> dict[str, Any]:
        """Execute command and return normalized result payload."""
        command_id = str(command.get("id") or "").strip()
        command_type = str(command.get("command_type") or "").strip().lower()
        payload = command.get("payload")
        payload = payload if isinstance(payload, dict) else {}

        if not command_id:
            return {
                "success": False,
                "error_code": "invalid_command",
                "error_message": "Missing command id.",
            }

        cached = self._state.get_command_result(command_id)
        if cached is not None:
            replayed = dict(cached)
            replayed.setdefault("result", {})
            replayed["result"]["replayed"] = True
            return replayed

        try:
            self._guard.validate(command_type=command_type, state=self._state.state)
            await emit_progress({"phase": "dispatched", "message": f"Executing {command_type}"})
            result = await self._guarded_execute(
                command_id=command_id, command_type=command_type, payload=payload, emit_progress=emit_progress
            )
            normalized = {"success": True, "result": result}
        except PolicyViolationError as exc:
            normalized = {
                "success": False,
                "error_code": "policy_violation",
                "error_message": str(exc),
                "result": {},
            }
        except RuntimeManagerError as exc:
            normalized = {
                "success": False,
                "error_code": "runtime_error",
                "error_message": str(exc),
                "result": {},
            }
        except Exception as exc:
            # An exception may name its own code. "internal_error" for every
            # failure meant the backend could not tell a transfer that
            # dropped (try again) from a build that does not match its pin
            # (trying again changes nothing) -- so it retried both, forever.
            normalized = {
                "success": False,
                "error_code": getattr(exc, "error_code", None) or "internal_error",
                "error_message": str(exc),
                "result": {},
            }

        # Guarantee JSON serializability before committing to the persistent state store
        try:
            import json
            import pydantic_core

            jsonable = pydantic_core.to_jsonable_python(normalized)
            json.dumps(jsonable)
            normalized = jsonable
        except Exception as exc:
            log.exception("Command result for %s (%s) is not JSON-serializable: %s", command_id, command_type, exc)
            normalized = {
                "success": False,
                "error_code": "result_not_serializable",
                "error_message": f"Handler result could not be serialized to JSON: {exc}",
                "result": {},
            }

        # A result can carry a secret for the backend alone -- the cluster
        # token a takeover asks for. It goes back on the command's own reply
        # and nowhere else: not into the replay cache on disk, not into the
        # events the backend stores.
        kept = _without_secrets(normalized)
        try:
            self._state.remember_command_result(command_id, kept)
        except OSError:
            log.warning("Failed to persist command result for %s (filesystem error)", command_id)
        self._events.add(
            event_type="command.finished",
            severity="info" if normalized.get("success") else "error",
            payload={"command_id": command_id, "command_type": command_type, **kept},
            correlation_id=command_id,
        )
        return normalized

    def running_command_ids(self) -> list[str]:
        """The commands this agent is executing right now.

        Said to the backend on every connect, which fails the rest of what it
        had sent here as lost (``StreamClient`` ``RUNNING_COMMANDS_HEADER``).
        """
        return [command_id for command_id, task in self._inflight.items() if not task.done()]

    async def _guarded_execute(
        self,
        *,
        command_id: str,
        command_type: str,
        payload: dict[str, Any],
        emit_progress: ProgressEmitter,
    ) -> dict[str, Any]:
        """Run ``_execute`` at most once per command id at a time.

        The backend re-dispatches in-flight commands on reconnect (so a command
        whose result frame was lost is not stuck forever).  That is safe for
        already-executed commands because ``handle`` replays their persisted
        result *before* reaching this method.  But if a prior execution is
        still running (e.g. the old websocket broke mid-deploy and the agent
        is still doing the work), re-running it would double-execute: two
        ``docker run`` calls, two containers.  In that case we do NOT run it
        a second time — we await the in-flight execution and report the same
        normalized result, so the new websocket's ``command_result`` frame
        carries the real outcome.
        """
        prev = self._inflight.get(command_id)
        if prev is None or prev.done():
            task = asyncio.create_task(
                self._in_turn(command_type=command_type, payload=payload, emit_progress=emit_progress),
                name=f"command:{command_id}",
            )
            self._inflight[command_id] = task
        else:
            log.warning(
                "Command %s re-dispatched while still executing; awaiting the in-flight run",
                command_id,
            )
            task = prev
        try:
            return await task
        finally:
            if self._inflight.get(command_id) is task:
                self._inflight.pop(command_id, None)

    async def _in_turn(
        self, *, command_type: str, payload: dict[str, Any], emit_progress: ProgressEmitter,
    ) -> dict[str, Any]:
        """Run the command when its kind may (``command_order``), saying meanwhile that it waits."""
        async with self._order.turn(command_type, notify=emit_progress):
            return await self._execute(command_type=command_type, payload=payload, emit_progress=emit_progress)

    async def _native_command(
        self, command_type: str, payload: dict[str, Any], emit_progress: ProgressEmitter
    ) -> dict[str, Any]:
        if self._native is None:
            from faden_agent.native import NativeError  # noqa: PLC0415

            raise NativeError(
                f"{command_type}: this machine has no native runtime support (macOS on Apple silicon only).",
                code="unsupported",
            )
        if command_type == NodeCommandType.STAGE_NATIVE_RUNTIME.value:
            self._guard.validate_image(str(payload.get("oci_image") or ""))
            return await self._native.stage_native_runtime(payload, emit_progress=emit_progress)
        handler = getattr(self._native, command_type)
        return await handler(payload)

    async def _execute(
        self, *, command_type: str, payload: dict[str, Any], emit_progress: ProgressEmitter,
    ) -> dict[str, Any]:
        # --- Ray lifecycle commands ---
        # Missing manager is an *error* (raise) so handle() normalizes it to
        # success=False / runtime_error. Returning a dict here would be
        # double-wrapped into success=True by _guarded_execute.
        if command_type == NodeCommandType.ENSURE_RAY_RUNTIME.value:
            if not self._ray:
                raise RuntimeManagerError("Ray manager not available")
            return await self._ray.ensure_runtime(payload)
        if command_type == NodeCommandType.START_RAY_HEAD.value:
            if not self._ray:
                raise RuntimeManagerError("Ray manager not available")
            return await self._ray.start_head(payload, emit_progress=emit_progress)
        if command_type == NodeCommandType.JOIN_RAY_CLUSTER.value:
            if not self._ray:
                raise RuntimeManagerError("Ray manager not available")
            return await self._ray.join_cluster(payload, emit_progress=emit_progress)
        if command_type == NodeCommandType.LEAVE_RAY_CLUSTER.value:
            if not self._ray:
                raise RuntimeManagerError("Ray manager not available")
            return await self._ray.leave_cluster(payload)
        if command_type == NodeCommandType.STOP_RAY.value:
            if not self._ray:
                raise RuntimeManagerError("Ray manager not available")
            return await self._ray.stop_ray(payload)
        if command_type == NodeCommandType.GET_RAY_STATUS.value:
            if not self._ray:
                raise RuntimeManagerError("Ray manager not available")
            return await self._ray.get_status(payload)
        if command_type == NodeCommandType.GET_RAY_SERVE_STATUS.value:
            if not self._ray:
                raise RuntimeManagerError("Ray manager not available")
            return await self._ray.get_serve_status(payload)
        if command_type == NodeCommandType.DESCRIBE_RAY_CLUSTER.value:
            if not self._ray:
                raise RuntimeManagerError("Ray manager not available")
            return await self._ray.describe_cluster(payload)
        if command_type == NodeCommandType.ENABLE_SERVE_DRAIN.value:
            if not self._ray:
                raise RuntimeManagerError("Ray manager not available")
            return await self._ray.enable_serve_drain(payload)
        if command_type == NodeCommandType.DRAIN_RAY_NODE.value:
            if not self._ray:
                raise RuntimeManagerError("Ray manager not available")
            return await self._ray.drain_ray_node(payload)
        if command_type == NodeCommandType.DESCRIBE_RAY_PLACEMENT.value:
            if not self._ray:
                raise RuntimeManagerError("Ray manager not available")
            return await self._ray.describe_placement(payload)
        if command_type == NodeCommandType.STOP_SERVE_REPLICAS.value:
            if not self._ray:
                raise RuntimeManagerError("Ray manager not available")
            return await self._ray.stop_serve_replicas(payload)
        if command_type == NodeCommandType.RUN_SERVE_APP.value:
            if not self._ray:
                raise RuntimeManagerError("Ray manager not available")
            await self._release_page_cache("a model start")
            return await self._ray.run_serve_app(payload)
        if command_type == NodeCommandType.SCALE_SERVE_APP.value:
            if not self._ray:
                raise RuntimeManagerError("Ray manager not available")
            await self._release_page_cache("a copy count change")
            return await self._ray.scale_serve_app(payload)
        if command_type == NodeCommandType.DELETE_SERVE_APP.value:
            if not self._ray:
                raise RuntimeManagerError("Ray manager not available")
            return await self._ray.delete_serve_app(payload)
        if command_type == NodeCommandType.MODEL_TLS_ROUTE.value:
            return await self._runtime.model_tls_route(payload)
        if command_type in _NATIVE_COMMANDS:
            return await self._native_command(command_type, payload, emit_progress)
        if command_type == NodeCommandType.SHUTDOWN_SERVE.value:
            if not self._ray:
                raise RuntimeManagerError("Ray manager not available")
            return await self._ray.shutdown_serve(payload)
        if command_type == NodeCommandType.ENSURE_RUNTIME_IMAGE.value:
            if not self._ray:
                raise RuntimeManagerError("Ray manager not available")
            return await self._ray.ensure_runtime_image(payload, emit_progress=emit_progress)
        if command_type == NodeCommandType.SERVE_RUNTIME_IMAGE.value:
            if not self._ray:
                raise RuntimeManagerError("Ray manager not available")
            return await self._ray.serve_runtime_image(payload, emit_progress=emit_progress)

        # --- Fabric planning probes (Phase 4A active validation) ---
        # Handled here rather than in the Ray manager: they are host network
        # facts, needed before any Ray runtime exists on the node.
        if command_type == NodeCommandType.VALIDATE_FABRIC_LISTEN.value:
            from faden_agent.network import handle_validate_fabric_listen

            return await handle_validate_fabric_listen(payload)
        if command_type == NodeCommandType.VALIDATE_FABRIC_CONNECT.value:
            from faden_agent.network import handle_validate_fabric_connect

            return await handle_validate_fabric_connect(payload)

        if command_type in {
            NodeCommandType.DEPLOY_WORKLOAD.value,
            NodeCommandType.UPDATE_WORKLOAD.value,
            NodeCommandType.START_WORKLOAD.value,
            NodeCommandType.RESTART_WORKLOAD.value,
        }:
            image = self._resolve_image(payload)
            if image:
                self._guard.validate_image(image)
            await self._release_page_cache("a workload start")
        if command_type == NodeCommandType.DEPLOY_WORKLOAD.value:
            return await self._runtime.deploy_workload(payload, emit_progress=emit_progress)
        if command_type == NodeCommandType.START_WORKLOAD.value:
            return await self._runtime.start_workload(payload, emit_progress=emit_progress)
        if command_type == NodeCommandType.STOP_WORKLOAD.value:
            return await self._runtime.stop_workload(payload)
        if command_type == NodeCommandType.RESTART_WORKLOAD.value:
            return await self._runtime.restart_workload(payload, emit_progress=emit_progress)
        if command_type == NodeCommandType.REMOVE_WORKLOAD.value:
            return await self._runtime.remove_workload(payload)
        if command_type == NodeCommandType.UPDATE_WORKLOAD.value:
            return await self._runtime.update_workload(payload, emit_progress=emit_progress)
        if command_type == NodeCommandType.REFRESH_INVENTORY.value:
            if self._on_refresh_inventory:
                self._on_refresh_inventory()
            return {"refresh_requested": True}
        if command_type == NodeCommandType.COLLECT_DIAGNOSTICS.value:
            return await self._runtime.collect_diagnostics()
        if command_type == NodeCommandType.SYNC_MODEL.value:
            synced = await self._runtime.sync_model(payload, emit_progress=emit_progress)
            if self._page_cache is not None and isinstance(synced, dict):
                await self._page_cache.after_sync(synced.get("model_dir_name"))
            return synced
        if command_type == NodeCommandType.REMOVE_MODEL.value:
            # Capability-gated (``model_remove``, advertised only with the native runtime): a machine
            # without it answers as an unknown command, as 0.2.12 would.
            if self._native is None:
                raise RuntimeManagerError("remove_model is not supported on this machine.")
            return await self._runtime.remove_model(payload, in_use=self._native.model_paths_in_use)
        if command_type == NodeCommandType.CHECK_INTERNET.value:
            from faden_agent.hf_download import check_internet  # noqa: PLC0415

            return await check_internet(payload, model_store_root=getattr(self._runtime, "_model_store_root", None))
        if command_type == NodeCommandType.FETCH_CONTAINER_LOGS.value:
            return await self._runtime.fetch_container_logs(payload)
        if command_type == NodeCommandType.SET_MAINTENANCE_MODE.value:
            enabled = bool(payload.get("enabled", True))
            self._state.state.maintenance_mode = enabled
            self._state.save()
            return {"maintenance_mode": enabled}
        if command_type == NodeCommandType.DRAIN_NODE.value:
            self._state.state.draining = True
            self._state.save()
            return {"draining": True}
        if command_type == NodeCommandType.RESUME_NODE.value:
            self._state.state.draining = False
            self._state.save()
            return {"draining": False}
        if command_type == NodeCommandType.HOST_OP.value:
            return {
                "accepted": False,
                "reason": "host_op not enabled by default on agent.",
            }
        if command_type == NodeCommandType.SYNC_NODE_PROFILE.value:
            profile, revision = synced_profile(payload)
            self._state.state.profile = profile
            self._state.save()
            log.info("Node profile synced: %s (revision %s)", profile.get("name") if profile else None, revision)
            # The revision confirms what was stored; the server shows the profile as applied on it.
            return {"synced": True, "revision": revision}
        if command_type == NodeCommandType.CHECK_SYSTEM_UPDATES.value:
            profile = self._state.state.profile or {}
            result = await system_updater.check_updates(
                emit_progress, update_config=profile.get("update_config"),
            )
            # A check that failed says so, and never reads "up to date".
            if result.get("error"):
                raise RuntimeManagerError(result["error"])
            return result
        if command_type == NodeCommandType.APPLY_SYSTEM_UPDATES.value:
            refusal = await self._serving_refusal(payload)
            if refusal:
                raise PolicyViolationError(refusal)
            profile = self._state.state.profile or {}
            ucfg = dict(profile.get("update_config") or {})
            scope = str(payload.get("scope", "all"))
            if "reboot_policy" in payload:
                ucfg["reboot_policy"] = payload["reboot_policy"]
            result = await system_updater.apply_updates(
                emit_progress, scope=scope, update_config=ucfg,
            )
            if result.get("error"):
                raise RuntimeManagerError(result["error"])
            return result
        raise RuntimeManagerError(f"Unsupported command type: {command_type}")

    async def _serving_refusal(self, payload: dict[str, Any]) -> str | None:
        """Why this machine must not install updates or reboot now; None when it may.

        An update can restart the container runtime or the GPU driver, and a reboot stops all that
        runs. The server refuses first, from what it stores (backend services/nodes/update_guard.py).
        This is the machine's own check of what runs on it: model containers this agent started,
        which a drain does not move, and the Ray runtime, which holds copies until a drain is done.
        Ray is accepted only with ``drain_checked``, which the server adds once its check passed;
        a server older than 0.7.5 never adds it.
        """
        try:
            running = await self._runtime.running_workloads()
        except Exception as exc:  # noqa: BLE001 - not knowing is a no
            return f"Could not check for model containers on this machine ({exc}). Nothing was installed."
        if running:
            return (
                f"Model containers run on this machine ({', '.join(running)}). Stop them before installing "
                "updates or rebooting: a drain does not move them."
            )
        if self._ray is None or payload.get("drain_checked") is True:
            return None
        try:
            ray_runs = await self._ray.runtime_running()
        except Exception as exc:  # noqa: BLE001 - not knowing is a no
            return f"Could not check whether Ray runs on this machine ({exc}). Nothing was installed."
        if ray_runs:
            return (
                "Ray runs on this machine, and the server has not confirmed that its drain is done. "
                "Drain the machine first."
            )
        return None

    @staticmethod
    def _resolve_image(payload: dict[str, Any]) -> str:
        """Extract image string from deploy/update payload."""
        image = str(payload.get("image") or "").strip()
        if image:
            return image
        provider_config = payload.get("provider_config")
        if isinstance(provider_config, dict):
            return str(provider_config.get("image") or "").strip()
        return ""
