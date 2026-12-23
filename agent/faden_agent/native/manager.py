"""The six native-runtime commands (C1 contract) and the workers they run.

A worker is ``vllm serve`` in its own session (process group), started from a
staged runtime with an environment built from nothing. Its record is written
durably before the command returns, so an agent that restarts -- a crash, an
upgrade, launchd's KeepAlive -- finds it again: a worker still running with
the recorded pid, creation time and arguments is adopted (no second cold
start); anything else is marked failed and what is left of its tree ended.
An agent stopping does not stop its workers; ``faden-agent stop`` and
``uninstall`` do (``darwin_service.stop_native_workers``).
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Awaitable, Callable, Collection, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import psutil

from faden_agent.model_puller import _lock_for_model_dir
from faden_agent.native import listeners
from faden_agent.native import packet_filter
from faden_agent.native import proc as procs
from faden_agent.native import sandbox as sandboxing
from faden_agent.native import stage as staging
from faden_agent.native import worker as workers
from faden_agent.native.common import (
    NativeError,
    NativePaths,
    check_digest,
    check_id,
    ensure_private_dir,
    read_json_nofollow,
    write_json_durable,
)
from faden_agent.native.engine_socket import EngineSocket, SocketRefused, folder_problem
from faden_agent.native.folders import clear_dir, fresh_dir
from faden_agent.native.keyfile import remove_key, write_key

log = logging.getLogger(__name__)

#: The model store M syncs into; snapshot paths must resolve inside it.
MODEL_STORE_ROOT = Path("/var/db/fadenstack/agent/models")
IPC_PATH_MAX = 103  # sizeof(sockaddr_un.sun_path) - 1 on macOS
RECORD_VERSION = 1
LIVE = ("starting", "ready")
#: This build runs one engine at a time. The number comes from the build, not from the configuration:
#: FADEN_NODE_AGENT_NATIVE_MAX_WORKERS can lower it (it is at least 1) but never raise it.
PREVIEW_MAX_ENGINES = 1
NOT_SERVICE_REFUSAL = "this build runs engines only as the Fadenstack service"
_HEADROOM = 1 << 30

FetchTar = Callable[..., Awaitable[Path | None]]
ProgressEmitter = Callable[[dict[str, Any]], Awaitable[None]]


def _env_hash(env: dict[str, str]) -> str:
    return "sha256:" + hashlib.sha256(json.dumps(env, sort_keys=True).encode()).hexdigest()


@dataclass
class _Handle:
    popen: subprocess.Popen[bytes] | None
    #: The server's number for the engine, and the socket behind it.
    port: int
    socket: EngineSocket
    watcher: asyncio.Task[None] | None = None


class NativeRuntimeManager:
    #: SIGTERM→SIGKILL grace when the agent itself ends a tree (timeout, restart cleanup).
    cleanup_grace_s: float = 10.0
    #: ... and when a new generation replaces a running one.
    restart_grace_s: float = 30.0
    #: At most this many seconds pass between two looks (``listeners.py``).
    listener_check_interval_s: float = listeners.CHECK_INTERVAL_S
    packet_filter_late_stop_s: float = packet_filter.LATE_STOP_S
    packet_filter_late_start_s: float = packet_filter.LATE_START_S
    #: After an engine stops, the account is looked at up to this many times, this long apart.
    outside_passes: int = 3
    outside_wait_s: float = 0.3

    def __init__(
        self,
        *,
        paths: NativePaths,
        fetch_tar: FetchTar | None = None,
        model_root: Path = MODEL_STORE_ROOT,
        max_workers: int = 1,
        on_capabilities: Callable[[dict[str, Any]], None] | None = None,
        poll_interval: float = 2.0,
        probe_metal: bool = True,
        sandbox: bool = True,
        sandbox_deny: list[Path] | None = None,
        sandbox_config_error: str | None = None,
        outside_check: bool | None = None,
        packet_filter_check: Callable[[], str | None] | None = None,
        frozen: bool | None = None,
    ) -> None:
        self.paths = paths
        self._fetch_tar = fetch_tar
        self._model_root = model_root
        self._max_workers = max(1, int(max_workers))
        self._on_capabilities = on_capabilities
        self._poll = poll_interval
        self._probe_metal = probe_metal
        #: Run the worker under sandbox-exec (native/sandbox.py), denying it the
        #: agent's state (credential, env file, model-TLS key). On by default.
        #: Wanted unless the operator said FADEN_NODE_AGENT_NATIVE_SANDBOX=0; a
        #: missing sandbox-exec then refuses starts (fails closed) instead of
        #: quietly running an unsandboxed worker.
        self._sandbox_wanted = bool(sandbox)
        self._sandbox_available = sandboxing.available()
        #: FADEN_NODE_AGENT_NATIVE_SANDBOX held something unknown: refuse every start.
        self._sandbox_config_error = sandbox_config_error
        self._sandbox = self._sandbox_wanted and self._sandbox_available and not sandbox_config_error
        if sandbox_config_error:
            log.error("Native workers are refused: %s", sandbox_config_error)
        self._sandbox_deny = list(sandbox_deny) if sandbox_deny is not None else [
            paths.root.parent, Path("/Library/Fadenstack"),
        ]
        self._handles: dict[str, _Handle] = {}
        #: Look at every other process of the account too, and end one that listens where it may not:
        #: only as the Mac service account (in a development run those are the developer's own).
        self._outside_check = listeners.runs_as_service_account() if outside_check is None else bool(outside_check)
        #: The packaged build (the PyInstaller one-file agent). It starts engines only in service mode, and its
        #: packet-filter check is always on; a developer build (from source) checks only in service mode.
        self._frozen = bool(getattr(sys, "frozen", False)) if frozen is None else bool(frozen)
        self._service_mode = self._outside_check
        self._pf_wanted = self._service_mode or self._frozen
        self._pf_check = packet_filter_check if packet_filter_check is not None else packet_filter.inactive_reason
        #: Why the rule was last found not active (None: active, or not checked); shown in the capabilities.
        self._pf_problem: str | None = None
        #: Since when the check's answer has been late (``packet_filter.Late``); this clock stands still while
        #: the Mac sleeps, so a Mac that wakes up gives the job its time.
        self._pf_late_since: float | None = None
        self._pf_off_said = False
        self._outside_finder = listeners.outside_families
        self._outside_end = listeners.end_outside
        self._outside_again = listeners.outside_again
        self._outside_still = listeners.still_running
        self._others_alive = listeners.others_alive
        #: What was found by the last look and is still there (None: clean); shown in the capabilities.
        self._leftover: str | None = None
        self._idle_task: asyncio.Task[None] | None = None
        self._sleep = asyncio.sleep
        self._outside_mutex = asyncio.Lock()
        #: Processes ended and not yet seen gone: (what was found, what was recorded about it).
        self._outside_pending: list[tuple[listeners.Outside, dict[str, Any]]] = []
        self._last_found = 0
        self._lock = asyncio.Lock()
        self._stage_locks: dict[str, asyncio.Lock] = {}
        self._metal: dict[str, Any] = {"unified_memory_bytes": psutil.virtual_memory().total, "source": "sysctl"}
        for directory in (paths.root, paths.runtimes, paths.workers, paths.logs):
            ensure_private_dir(directory)

    def _engine_limit(self) -> int:
        """Engines at once: the build's limit first, then the configured number when it is lower."""
        return min(PREVIEW_MAX_ENGINES, self._max_workers)

    # ── the packet-filter rule for the service account ────────────

    def _packet_filter_now(self) -> str | None:
        """Why the rule is not active, or None; None too when the check is off (a developer build outside service mode)."""
        if not self._pf_wanted:
            return None
        try:
            why = self._pf_check()
        except Exception as exc:  # noqa: BLE001 - what cannot be checked is not active
            why = f"the status could not be checked ({type(exc).__name__})"
        late, since = isinstance(why, packet_filter.Late), self._pf_late_since
        if late and since is None:
            self._pf_late_since = time.monotonic()
            log.warning("The packet-filter check is late: %s. Waiting for its next answer.", why)
        elif not late and since is not None:
            self._pf_late_since = None
            log.warning("The packet-filter check answered again after %.0f s of waiting: %s.",
                        time.monotonic() - since, why or "the rule is active")
        # While it stays late only its age changes: said once.
        if why != self._pf_problem and not (late and isinstance(self._pf_problem, packet_filter.Late)):
            self._pf_problem = why
            if self._on_capabilities is not None:
                self._on_capabilities(self.capabilities())
        return why

    async def _packet_filter_refusal(self) -> str | None:
        """The sentence that refuses a start, or None."""
        if not self._pf_wanted:
            if not self._pf_off_said:
                self._pf_off_said = True
                log.info("The packet-filter rule is not checked: this is a developer build outside the service.")
            return None
        why = await asyncio.to_thread(self._packet_filter_now)
        if why is None:
            return None
        return f"the packet-filter rule for the service account is not active ({why}); see `faden-agent status`"

    async def _wait_for_late_packet_filter(self) -> None:
        """Give a late answer its time before a start. Called without a lock, so that no stop waits for it."""
        if not self._pf_wanted:
            return
        deadline = time.monotonic() + self.packet_filter_late_start_s
        while isinstance(await asyncio.to_thread(self._packet_filter_now), packet_filter.Late):
            if time.monotonic() >= deadline:
                return
            await self._sleep(min(1.0, self.packet_filter_late_start_s))

    def _packet_filter_stop_reason(self) -> str | None:
        """Why running engines have to stop now, or None: a late answer counts only once it has stayed away."""
        why = self._packet_filter_now()
        since = self._pf_late_since
        if isinstance(why, packet_filter.Late) and since is not None:
            if time.monotonic() - since < self.packet_filter_late_stop_s:
                return None
        return why

    async def _stop_all_for_packet_filter(self, why: str) -> None:
        reason = f"stopped by the agent: the packet-filter rule for the service account is not active ({why})"
        for record in await asyncio.to_thread(self._live_records):
            deployment_id = record["deployment_id"]
            await self._stop_for_listener(
                deployment_id, self._handles.get(deployment_id), record, reason, look=False,
                stopped_by="packet_filter",
            )

    # ── records ───────────────────────────────────────────────────

    def _record(self, deployment_id: str) -> dict[str, Any] | None:
        return read_json_nofollow(self.paths.worker_record(deployment_id))

    def _save(self, record: dict[str, Any]) -> None:
        write_json_durable(self.paths.worker_record(record["deployment_id"]), record)

    def _records(self) -> list[dict[str, Any]]:
        return self._scan()[0]

    def model_paths_in_use(self) -> tuple[list[str], int]:
        """Snapshot paths a worker may still be reading, and how many records are unreadable.

        Every record that is not stopped counts, and a failed one only while its process lives; a
        record without an absolute path is returned as it is (the caller refuses it).
        """
        good, bad = self._scan()
        paths = []
        for r in good:
            state = r.get("state")
            if state == "stopped" or (state == "failed" and self._leader(r) is None):
                continue
            paths.append(str((r.get("model") or {}).get("snapshot_path") or "?"))
        return paths, len(bad)

    def _scan(self) -> tuple[list[dict[str, Any]], list[Path]]:
        """Valid records, and the paths of the ones that are not (reported, never ignored)."""
        good: list[dict[str, Any]] = []
        bad: list[Path] = []
        for path in sorted(self.paths.workers.glob("*.json")):
            record = read_json_nofollow(path)
            try:
                if not record or record.get("deployment_id") != path.stem:
                    raise procs.BadRecord("unreadable or not this deployment's")
                procs.validate(record)
            except procs.BadRecord as exc:
                # Written atomically, so this is not a crash mid-write: say so loudly.
                log.error("Native worker record %s is corrupt (%s); its processes are found by their marker", path, exc)
                bad.append(path)
                continue
            good.append(record)
        return good, bad

    def sandbox_state(self) -> dict[str, Any]:
        return {"wanted": self._sandbox_wanted, "available": self._sandbox_available, "active": self._sandbox,
                "config_error": self._sandbox_config_error}

    # ── capabilities ──────────────────────────────────────────────

    def capabilities(self) -> dict[str, Any]:
        # native_sandbox false: workers would run (or are refused) without the sandbox.
        # native_engine_socket: the engine serves on a private Unix socket, not on a loopback port.
        return {"native_runtime": 1, "native_sandbox": self._sandbox, "native_engine_socket": True,
                "metal": dict(self._metal),
                "native_outside_listener": self._leftover, "native_packet_filter": self._pf_problem}

    async def refresh_metal(self) -> None:
        """``recommended_max_working_set_bytes`` from the staged runtime's mlx; absent before staging."""
        runtime = self._newest_runtime(None)
        if runtime is None or not self._probe_metal:
            return
        venv = runtime / "runtime" / "venv"
        code = "import json, mlx.core as mx; f = getattr(mx, 'device_info', None) or mx.metal.device_info; print(json.dumps(f()))"
        try:
            with tempfile.TemporaryDirectory(prefix="probe-", dir=self.paths.root, ignore_cleanup_errors=True) as home:
                proc = await asyncio.create_subprocess_exec(
                    str(venv / "bin" / "python"), "-I", "-c", code,
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
                    env=workers.probe_env(home, venv), start_new_session=True,
                )
                try:
                    out, _ = await asyncio.wait_for(proc.communicate(), timeout=60)
                except TimeoutError:
                    proc.kill()
                    await proc.communicate()
                    raise
            info = json.loads(out.decode().strip().splitlines()[-1])
            value = int(info["max_recommended_working_set_size"])
        except Exception as exc:  # noqa: BLE001 - the estimate stands in
            log.warning("Could not read Metal's recommended working set from the runtime: %s", exc)
            return
        self._metal = {
            "unified_memory_bytes": int(info.get("memory_size") or self._metal["unified_memory_bytes"]),
            "recommended_max_working_set_bytes": value,
            "source": "mlx",
        }
        if self._on_capabilities is not None:
            self._on_capabilities(self.capabilities())

    # ── staging ───────────────────────────────────────────────────

    def _staged(self) -> list[dict[str, Any]]:
        out = []
        if not self.paths.runtimes.is_dir():
            return out
        for bundle in sorted(self.paths.runtimes.iterdir()):
            if bundle.name.startswith(".") or not bundle.is_dir():
                continue
            for layer in sorted(bundle.iterdir()):
                stamp = staging.read_stamp(layer) if not layer.name.startswith(".") else None
                if stamp:
                    out.append({
                        "bundle_id": bundle.name,
                        "layer_digest": stamp["layer_digest"],
                        "runtime_root": str(layer / "runtime"),
                        "staged_at": stamp.get("staged_at"),
                        "engines": stamp.get("engines"),
                    })
        return out

    def _newest_runtime(self, bundle_id: str | None, layer_digest: str | None = None) -> Path | None:
        staged = [s for s in self._staged() if bundle_id is None or s["bundle_id"] == bundle_id]
        if layer_digest:
            staged = [s for s in staged if s["layer_digest"] == layer_digest]
        if not staged:
            return None
        best = max(staged, key=lambda s: s.get("staged_at") or 0)
        return Path(best["runtime_root"]).parent

    async def stage_native_runtime(
        self, payload: dict[str, Any], *, emit_progress: ProgressEmitter | None = None
    ) -> dict[str, Any]:
        bundle_id = check_id(payload.get("bundle_id"), "bundle_id")
        config_digest = (
            check_digest(payload.get("config_digest"), "config_digest") if payload.get("config_digest") else None
        )
        rootfs_digest = (
            check_digest(payload.get("rootfs_digest"), "rootfs_digest") if payload.get("rootfs_digest") else None
        )
        interpreter_path = payload.get("interpreter_path")
        interpreter_path = str(interpreter_path) if interpreter_path else None
        rewrite = payload.get("pyvenv_home_rewrite")
        rewrite = True if rewrite is None else bool(rewrite)
        layer_digest = check_digest(payload.get("layer_digest"), "layer_digest")
        size = workers._int(payload.get("size_bytes"), "size_bytes", 1, staging.MAX_UNPACKED)
        unpacked = payload.get("unpacked_size_bytes")
        unpacked = None if unpacked in (None, "") else workers._int(unpacked, "unpacked_size_bytes", 1, staging.MAX_UNPACKED)
        image = str(payload.get("oci_image") or "")
        tag = str(payload.get("tag") or "")
        if not image:
            raise NativeError("oci_image is required")
        if tag and ":" not in image.rsplit("/", 1)[-1]:
            image = f"{image}:{tag}"
        lock = self._stage_locks.setdefault(bundle_id, asyncio.Lock())
        async with lock:
            final = self.paths.runtime_dir(bundle_id, layer_digest)
            if staging.is_staged(self.paths, bundle_id, layer_digest):
                return {"ok": True, "staged": True, "runtime_root": str(final / "runtime"),
                        "layer_digest": layer_digest, "fetched": False}
            if self._fetch_tar is None:
                raise NativeError("no image transfer configured", code="unsupported")
            ensure_private_dir(self.paths.downloads)
            # docker save may hand over the layer compressed (containerd store) or
            # not (classic): room for the larger tar, the extracted tree, and a margin.
            tree = unpacked or size * 4
            need = max(size, tree) + tree + _HEADROOM
            free = shutil.disk_usage(self.paths.root).free
            if free < need:
                raise NativeError(f"{free >> 20} MiB free, staging needs about {need >> 20} MiB", code="disk_space")
            tar = await self._fetch_tar(
                image=image, expect_rootfs=rootfs_digest, directory=self.paths.downloads, emit_progress=emit_progress
            )
            if tar is None:
                raise NativeError("no room to keep the runtime image for verification", code="disk_space")
            try:
                if emit_progress is not None:
                    await emit_progress({"phase": "extracting", "message": f"Verifying and extracting {image}"})
                root = await asyncio.to_thread(
                    staging.stage_from_tar, Path(tar), paths=self.paths, bundle_id=bundle_id,
                    config_digest=config_digest, layer_digest=layer_digest, size_bytes=size,
                    unpacked_size_bytes=unpacked, rootfs_digest=rootfs_digest,
                    interpreter_path=interpreter_path, pyvenv_home_rewrite=rewrite,
                )
            finally:
                Path(tar).unlink(missing_ok=True)
        log.info("Staged native runtime %s %s at %s", bundle_id, layer_digest, root)
        await self.refresh_metal()
        return {"ok": True, "staged": True, "runtime_root": str(root / "runtime"),
                "layer_digest": layer_digest, "fetched": True}

    async def native_runtime_status(self, _payload: dict[str, Any] | None = None) -> dict[str, Any]:
        good, bad = self._scan()
        return {
            "ok": True,
            "staged": [{k: s[k] for k in ("bundle_id", "layer_digest", "runtime_root")} for s in self._staged()],
            "workers": [self._public(r) for r in good]
            + [{"deployment_id": p.stem, "state": "unknown_record", "path": str(p)} for p in bad],
            "max_workers": self._engine_limit(),
            "sandbox": self.sandbox_state(),
        }

    # ── workers ───────────────────────────────────────────────────

    @staticmethod
    def _public(record: dict[str, Any]) -> dict[str, Any]:
        keys = ("deployment_id", "generation", "state", "pid", "port", "served_model_name",
                "started_at", "ready_at", "exit_code", "last_error", "stopped_at", "bundle_id", "layer_digest")
        return {k: record.get(k) for k in keys}

    async def start_native_worker(self, payload: dict[str, Any]) -> dict[str, Any]:
        rolled_back: list[str] = []
        try:
            return await NativeRuntimeManager._start_native_worker(self, payload, rolled_back)
        finally:
            for deployment_id in rolled_back:  # a start that failed after it began: its processes are gone now
                await self._look_after_stop(deployment_id)

    async def _start_native_worker(self, payload: dict[str, Any], rolled_back: list[str]) -> dict[str, Any]:
        spec = workers.parse_spec(payload, model_root=self._model_root)
        if self._sandbox_config_error:
            raise NativeError(self._sandbox_config_error, code="sandbox_config_invalid")
        if self._sandbox_wanted and not self._sandbox_available:
            raise NativeError(
                f"{sandboxing.SANDBOX_EXEC} is missing, so the worker cannot be sandboxed away from the "
                "agent's credential; refusing to start it. Set FADEN_NODE_AGENT_NATIVE_SANDBOX=0 to run "
                "unsandboxed deliberately.",
                code="sandbox_unavailable",
            )
        # The model's lock (the one a sync and remove_model take) is held while the worker starts and its
        # record is saved, so a removal either sees the worker or finishes before it begins.
        model_dir = self._model_root.resolve(strict=False) / spec.snapshot.relative_to(self._model_root.resolve(strict=False)).parts[0]
        # The wait for a late packet-filter answer comes before both locks; under them the answer has to be there.
        await self._wait_for_late_packet_filter()
        # Model lock first, then the manager lock: a long sync of this model must never hold the manager
        # lock, or a stop (of any deployment) would wait for the whole copy.
        async with _lock_for_model_dir(model_dir), self._lock:
            if self._frozen and not self._service_mode:
                raise NativeError(NOT_SERVICE_REFUSAL, code="not_service")
            refusal = await self._packet_filter_refusal()
            if refusal is not None:
                raise NativeError(refusal, code="packet_filter")
            key_path = self.paths.watermark_key(spec.deployment_id)
            socket_path = self.paths.engine_socket(spec.deployment_id)
            watermark = {"watermark_key_version": spec.watermark_config["key_version"]} if spec.watermark_config else {}
            runtime = self._newest_runtime(spec.bundle_id, spec.layer_digest)
            stamp = staging.read_stamp(runtime) if runtime is not None else None
            if spec.watermark_config is not None and stamp is not None and not workers.supports_watermark(stamp.get("engines")):
                raise NativeError("watermark_config requires vLLM 0.35 or later", code="watermark_unsupported")
            current = self._record(spec.deployment_id)
            if current and current.get("state") in LIVE and self._leader(current) is not None:
                same = (
                    current.get("generation") == spec.generation
                    and runtime is not None
                    and current.get("cmd_sha256") == procs.cmd_hash(
                        workers.argv(spec, runtime / "runtime" / "venv", socket_path, key_path)
                    )
                    and current.get("env_sha256") == _env_hash(spec.env)
                    and current.get("watermark_key_version") == watermark.get("watermark_key_version")
                )
                if same:
                    if current.get("metrics_token_sha256") != spec.metrics_token_sha256:
                        # The engine does not know it: only the agent asks for the token.
                        current["metrics_token_sha256"] = spec.metrics_token_sha256
                        self._save(current)
                    return {"ok": True, "pid": current["pid"], "port": current["port"],
                            "started_at": current["started_at"], "existing": True, **watermark}
                # A new generation or a changed payload: the old engine goes first (C1 contract).
                log.info("Restarting native worker %s: generation %s -> %s",
                         spec.deployment_id, current.get("generation"), spec.generation)
                await self._stop_locked(spec.deployment_id, current, grace_s=self.restart_grace_s)
            live = [r for r in self._records() if r.get("state") in LIVE and r["deployment_id"] != spec.deployment_id
                    and self._leader(r) is not None]
            # Under the manager lock, with the engines counted here: those running, those starting, those
            # an agent restart adopted (they all have a live record).
            if len(live) >= self._engine_limit():
                names = ", ".join(r["deployment_id"] for r in live)
                raise NativeError(
                    f"this machine runs at most {self._engine_limit()} native worker(s); {names} is running",
                    code="worker_exists",
                )
            if any(r.get("port") == spec.port for r in live):
                raise NativeError(f"port {spec.port} names another engine on this machine", code="port_in_use")
            if self._outside_check:
                refusal = await asyncio.to_thread(self._outside_gate)
                if refusal is not None:
                    raise NativeError(refusal, code="network_listener")
            if runtime is None:
                raise NativeError(f"runtime {spec.bundle_id} is not staged", code="not_staged")
            if stamp is None:
                raise NativeError(f"runtime {runtime} has no valid staged stamp", code="not_staged")
            venv = runtime / "runtime" / "venv"
            if self.paths.ipc_path_length(spec.deployment_id) > IPC_PATH_MAX:
                raise NativeError(
                    f"the state directory is too long: the worker's IPC socket path would be "
                    f"{self.paths.ipc_path_length(spec.deployment_id)} characters (limit {IPC_PATH_MAX}); "
                    f"use a shorter state directory than {self.paths.root}", code="state_dir_too_long")
            home, tmp = self.paths.home(spec.deployment_id), self.paths.tmp(spec.deployment_id)
            for folder in (home, tmp):
                fresh_dir(folder)  # before the sandbox's rules name them
            os.mkdir(home / "hf", 0o700)
            unsafe = folder_problem(tmp)
            if unsafe is not None:
                raise NativeError(f"no engine is started: {unsafe}, so its socket would not be private", code="socket_folder")
            argv = workers.argv(spec, venv, socket_path, key_path)
            if self._sandbox:
                argv = sandboxing.wrap(argv, sandboxing.profile(
                    denied=self._sandbox_deny,
                    readable=[runtime, self._model_root],
                    writable=[home, tmp],
                    tmp=tmp,
                ))
            env = workers.environment(spec, self.paths, venv)
            log_path = self.paths.log_file(spec.deployment_id)
            workers.rotate_if_big(log_path, 0)  # a new start, a fresh log (the last run's stays as .1)
            size = workers.snapshot_bytes(spec.snapshot)
            async with contextlib.AsyncExitStack() as rollback:
                fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
                try:
                    if spec.watermark_config is not None:
                        rollback.callback(remove_key, key_path)
                        write_key(key_path, spec.watermark_config["key"])
                    os.write(fd, f"faden: starting {spec.deployment_id} generation {spec.generation}: "
                                 f"{' '.join(workers.vllm_args(spec, venv, socket_path))}"
                                 f"{' (sandboxed)' if self._sandbox else ''}\n".encode())
                    popen = subprocess.Popen(  # noqa: S603 - argv list, no shell interpolation
                        argv, stdin=subprocess.DEVNULL, stdout=fd, stderr=subprocess.STDOUT, env=env,
                        cwd=str(tmp), start_new_session=True, close_fds=True,
                        umask=0o077,  # the engine makes its socket: for this account only
                    )
                    rollback.push_async_callback(self._stop_failed_start, spec.deployment_id, popen, rolled_back)
                finally:
                    os.close(fd)
                try:
                    created = psutil.Process(popen.pid).create_time()
                except psutil.Error:
                    created = time.time()
                record = {
                    "v": RECORD_VERSION,
                    "deployment_id": spec.deployment_id,
                    "generation": spec.generation,
                    "bundle_id": spec.bundle_id,
                    "layer_digest": stamp["layer_digest"],
                    "pid": popen.pid,
                    "pgid": popen.pid,
                    "started_at": created,
                    "argv": argv,
                    "sandboxed": self._sandbox,
                    "marker": workers.marker(spec.deployment_id, spec.generation),
                    "cmd_sha256": procs.cmd_hash(argv),
                    "env_sha256": _env_hash(spec.env),
                    **watermark,
                    "metrics_token_sha256": spec.metrics_token_sha256,
                    "port": spec.port,
                    "socket": str(socket_path),
                    "socket_id": None,
                    "served_model_name": spec.served_model_name,
                    "model": {**spec.model_info, "name": spec.model_name, "snapshot_path": str(spec.snapshot),
                              "bytes": size},
                    "runtime_root": str(runtime / "runtime"),
                    "log_path": str(log_path),
                    "timeout_s": spec.start_timeout_s or workers.ready_timeout(size),
                    "state": "starting",
                    "ready_at": None,
                    "exit_code": None,
                    "last_error": None,
                    "stopped_at": None,
                }
                self._save(record)
                self._watch(spec.deployment_id, _Handle(popen, spec.port, EngineSocket(socket_path)))
                rollback.pop_all()
            log.info("Started native worker %s (pid %s)", spec.deployment_id, popen.pid)
            self._start_idle_look()
            return {"ok": True, "pid": popen.pid, "port": spec.port, "started_at": created, **watermark}

    async def _stop_failed_start(self, deployment_id: str, popen: subprocess.Popen[bytes], rolled_back: list[str]) -> None:
        rolled_back.append(deployment_id)
        found = await asyncio.to_thread(procs.marked, uid=os.getuid(), prefix=f"{deployment_id}:")
        # macOS may not expose the marker while the child is still in the launch shim.
        if popen.poll() is None and all(proc.pid != popen.pid for proc in found):
            with contextlib.suppress(psutil.NoSuchProcess):
                found.append(psutil.Process(popen.pid))
        await asyncio.to_thread(procs.stop_processes, found, grace_s=self.cleanup_grace_s, reap=popen.poll)

    def _leader(self, record: dict[str, Any]) -> psutil.Process | None:
        handle = self._handles.get(record["deployment_id"])
        if handle is not None and handle.popen is not None and handle.popen.pid == record.get("pid"):
            # Our own child: its exit is known exactly.
            if handle.popen.poll() is not None:
                return None
            try:
                return psutil.Process(handle.popen.pid)
            except psutil.Error:
                return None
        return procs.matching(record)

    def _watch(self, deployment_id: str, handle: _Handle) -> None:
        old = self._handles.get(deployment_id)
        if old is not None and old.watcher is not None:
            old.watcher.cancel()
        self._handles[deployment_id] = handle
        handle.watcher = asyncio.create_task(self._watcher(deployment_id, handle), name=f"native-{deployment_id}")

    def engine_socket(self, port: int) -> EngineSocket | None:
        """The socket of the engine the server knows by *port*; None when this agent watches none. Any thread."""
        return next((h.socket for h in list(self._handles.values()) if h.port == port), None)

    async def _probe_ready(self, socket: EngineSocket, served: str) -> bool:
        if socket.problem() is not None:
            return False  # not made yet, or not one to use
        try:
            transport = httpx.AsyncHTTPTransport(uds=str(socket.path))
            async with httpx.AsyncClient(timeout=2.0, transport=transport) as client:
                response = await client.get("http://localhost/v1/models")
            if response.status_code != 200:
                return False
            return any(m.get("id") == served for m in response.json().get("data") or [] if isinstance(m, dict))
        except (httpx.HTTPError, ValueError, AttributeError):
            return False

    def _listener_violation(self, record: dict[str, Any], leader: psutil.Process | None) -> str | None:
        found = procs.collect(record, leader)
        return listeners.violation(found)

    async def _stop_for_listener(
        self, deployment_id: str, handle: _Handle | None, record: dict[str, Any], reason: str,
        extra: dict[str, Any] | None = None, look: bool = True, stopped_by: str = "listener",
    ) -> None:
        async with self._lock:
            if self._handles.get(deployment_id) is not handle:
                return
            record = self._record(deployment_id) or record
            if record.get("state") not in LIVE:
                return  # stopped meanwhile, by another look
            record.update(state="failed", stopped_by=stopped_by, last_error=reason, **(extra or {}))
            self._save(record)  # before stopping: a status asked meanwhile says why
            log.error("Native worker %s %s", deployment_id, reason)
            await self._stop_record(record, grace_s=self.cleanup_grace_s)
            remove_key(self.paths.watermark_key(deployment_id))
            record.update(stopped_at=time.time())
            self._save(record)
        if look:
            await self._look_after_stop(deployment_id)

    # ── processes of the account outside every engine ─────────────

    def _live_records(self) -> list[dict[str, Any]]:
        return [r for r in self._records() if r.get("state") in LIVE]

    def _outside_scan(self) -> list[listeners.Outside]:
        families: set[int] = set()
        for record in self._live_records():
            families.update(p.pid for p in procs.collect(record, self._leader(record)))
        found = self._outside_finder(os.getuid(), families)
        if found and all(entry.unreadable for entry in found):
            # Nothing but "did not answer": each process is looked at again at once; only what is still there counts.
            found = [again for entry in found for again in self._outside_again(entry, os.getuid(), families)]
        return found

    def _outside_end_all(self, found: list[listeners.Outside], deployments: list[str]) -> list[dict[str, Any]]:
        """End the ones that listen where they may not (never one whose sockets could not be read)."""
        infos = []
        for entry in found:
            result = self._outside_end(entry, os.getuid())
            info = {"pid": entry.pid, "name": entry.name, "exe": entry.exe,
                    "address": entry.where if not entry.unreadable else None, "kind": entry.kind or None,
                    "unreadable": entry.unreadable or None, "kill": result, "afterwards": None}
            log.error("Outside process %s (%s, %s) %s: kill %s", entry.pid, entry.name, entry.exe,
                      f"{'had a connection' if entry.connection else 'listened'} on {entry.where} ({entry.kind})" if not entry.unreadable
                      else f"has sockets that could not be read ({entry.unreadable})", result)
            if result == "sent":
                self._outside_pending.append((entry, {**info, "deployments": list(deployments)}))
            infos.append(info)
        return infos

    def _outside_confirm(self) -> None:
        """The pass after a kill says whether the process is gone, next to the kill result."""
        keep = []
        for entry, info in self._outside_pending:
            info["afterwards"] = "still running" if self._outside_still(entry) else "ended"
            log.error("Outside process %s (%s): kill %s, afterwards %s", entry.pid, entry.name, info["kill"], info["afterwards"])
            for deployment_id in info["deployments"]:
                record = self._record(deployment_id)
                if record is not None and (record.get("outside_process") or {}).get("pid") == entry.pid:
                    record["outside_process"] = {k: v for k, v in info.items() if k != "deployments"}
                    self._save(record)
            if info["afterwards"] == "still running":
                keep.append((entry, info))
        self._outside_pending = keep

    def _outside_gate(self) -> str | None:
        """Before a start: why none may begin while a process of the account listens where it may not, or None."""
        self._outside_confirm()
        found = self._outside_scan()
        if not found:
            return None
        self._outside_end_all(found, [])
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and any(self._outside_still(e) for e in found if not e.unreadable):
            time.sleep(0.1)
        left = self._outside_scan()
        if not left:
            return None
        return (f"no engine is started: {left[0].describe()}"
                f"{f' (and {len(left) - 1} more)' if len(left) > 1 else ''}. "
                "End that process before starting the deployment again.")

    async def _outside_pass(self, stopped: Collection[str] = ()) -> bool:
        """The look at the account's other processes, repeated until clean (bounded); True when it found any.

        *stopped*: engines that stopped just before; what is found is recorded in theirs too.
        """
        async with self._outside_mutex:
            return await self._outside_rounds(list(stopped))

    async def _outside_rounds(self, stopped: list[str]) -> bool:
        ids = list(stopped)
        found_any = False
        left: list[listeners.Outside] = []
        for n in range(max(1, self.outside_passes)):
            if n:
                await asyncio.sleep(self.outside_wait_s)
            await asyncio.to_thread(self._outside_confirm)
            left = await asyncio.to_thread(self._outside_scan)
            if not left:
                break
            found_any = True
            ids += [d for d in await self._outside_act(left, ids) if d not in ids]
        self._set_leftover(left)
        return found_any

    def _set_leftover(self, left: list[listeners.Outside]) -> None:
        text = None
        if left:
            text = (f"{left[0].describe()}{f' (and {len(left) - 1} more)' if len(left) > 1 else ''} "
                    f"was still there after {self.outside_passes} looks")
            log.error("Outside process %s", text)
        if text != self._leftover:
            self._leftover = text
            if self._on_capabilities is not None:
                self._on_capabilities(self.capabilities())
        if text is not None:
            self._start_idle_look()

    def _write_outside(self, deployment_ids: Iterable[str], info: dict[str, Any]) -> None:
        for deployment_id in deployment_ids:
            record = self._record(deployment_id)
            if record is not None:
                record["outside_process"] = info
                self._save(record)

    async def _outside_act(self, found: list[listeners.Outside], also: Collection[str] = ()) -> list[str]:
        """End the processes found that listen where they may not, and stop every live engine.

        *also*: engines that already stopped; they get the record of it. Returns the engines it stopped.
        """
        live = await asyncio.to_thread(self._live_records)
        live_ids = [r["deployment_id"] for r in live]
        others = [d for d in also if d not in live_ids]
        infos = await asyncio.to_thread(self._outside_end_all, found, live_ids + others)
        first, info = found[0], infos[0]
        reason = (f"stopped by the agent: another process of this account, {first.describe()}"
                  f"{f' (and {len(found) - 1} more)' if len(found) > 1 else ''}; kill: {info['kill']}")
        await asyncio.to_thread(self._write_outside, others, info)
        for record in live:
            deployment_id = record["deployment_id"]
            await self._stop_for_listener(deployment_id, self._handles.get(deployment_id), record, reason,
                                          {"outside_process": info}, look=False)
        return live_ids

    # ── the look after a stop, at the start, and while the account is not quiet ──

    async def _look_after_stop(self, deployment_id: str) -> None:
        """Right after an engine's processes are gone (call without the manager lock)."""
        if not self._outside_check:
            return
        try:
            await self._outside_pass([deployment_id])
        except Exception:  # noqa: BLE001 - what cannot be checked stays open for the next look
            log.exception("The look at the account's other processes after a stop failed")
        self._start_idle_look()

    def _start_idle_look(self) -> None:
        if not self._outside_check:
            return
        if self._idle_task is None or self._idle_task.done():
            self._idle_task = asyncio.create_task(self._idle_look(), name="native-outside-look")

    def _wants_idle_look(self) -> bool:
        return self._leftover is not None or self._others_alive(os.getuid())

    async def _idle_look(self) -> None:
        """While no engine is live: look at most one interval apart as long as the account has a process beside the four daemons."""
        while True:
            try:
                if not await asyncio.to_thread(self._wants_idle_look):
                    return
                if not await asyncio.to_thread(self._live_records):
                    await self._outside_pass(self._recent_stops())
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("The look at the account's other processes failed")
            await self._sleep(self.listener_check_interval_s / 2)

    def _recent_stops(self) -> list[str]:
        """Engines whose record is the place to write what is found while none runs: the last one stopped."""
        stopped = [r for r in self._records() if r.get("stopped_at")]
        stopped.sort(key=lambda r: r["stopped_at"])
        return [r["deployment_id"] for r in stopped[-1:]]

    async def _watcher(self, deployment_id: str, handle: _Handle) -> None:
        last_listener_check = float("-inf")
        while True:
            record = self._record(deployment_id)
            if not record or record.get("state") not in LIVE or self._handles.get(deployment_id) is not handle:
                return
            log_path = Path(record["log_path"])
            if self._leader(record) is None:
                async with self._lock:
                    if self._handles.get(deployment_id) is not handle:
                        return
                    code = handle.popen.poll() if handle.popen is not None else None
                    record.update(state="failed", exit_code=code,
                                  last_error=workers.last_error(log_path) or f"the worker exited (code {code})")
                    # Its children may outlive it: the recorded ones are still found.
                    await asyncio.to_thread(procs.stop_worker, record, None, grace_s=self.cleanup_grace_s / 2)
                    remove_key(self.paths.watermark_key(deployment_id))
                    self._save(record)
                log.warning("Native worker %s exited: %s", deployment_id, record["last_error"])
                await self._look_after_stop(deployment_id)
                return
            leader = self._leader(record)
            family = procs.family_of(leader) if leader is not None else []
            if family and family != record.get("family"):
                # Kept so a descendant that leaves the group (setsid) is still stopped.
                record["family"] = procs.trim_family([*(record.get("family") or []), *family])
                self._save(record)
            # Every pass that is half an interval after the last look, and the first one at once.
            if time.monotonic() - last_listener_check >= self.listener_check_interval_s / 2:
                last_listener_check = time.monotonic()
                try:
                    why = await asyncio.to_thread(self._listener_violation, record, leader)
                except Exception as exc:  # noqa: BLE001 - what cannot be checked is not allowed to run
                    why = f"could not be checked ({type(exc).__name__}: {exc})"
                if why is not None:
                    await self._stop_for_listener(deployment_id, handle, record, f"stopped by the agent: the engine {why}")
                    return
                if self._pf_wanted:
                    off = await asyncio.to_thread(self._packet_filter_stop_reason)
                    if off is not None:
                        await self._stop_all_for_packet_filter(off)
                        if self._outside_check:
                            await self._look_after_stop(deployment_id)
                        return
                if self._outside_check:
                    try:
                        if await self._outside_pass():
                            return
                    except Exception as exc:  # noqa: BLE001 - what cannot be checked is not allowed to run
                        log.exception("The look at the account's other processes failed")
                        await self._stop_for_listener(
                            deployment_id, handle, record,
                            f"stopped by the agent: the account's other processes could not be checked ({type(exc).__name__}: {exc})")
                        return
            if record["state"] == "ready":
                why = handle.socket.problem()
                if why is not None:  # nothing reaches the engine any more: the server starts it again
                    await self._stop_for_listener(
                        deployment_id, handle, record, f"stopped by the agent: {why}", stopped_by="socket")
                    return
            if record["state"] == "starting":
                if await self._probe_ready(handle.socket, record["served_model_name"]):
                    try:
                        handle.socket = handle.socket.recorded()
                    except SocketRefused:
                        continue  # it changed since the probe: looked at again
                    record = self._record(deployment_id) or record  # a repeated start may have changed the token
                    record.update(state="ready", ready_at=time.time(), socket_id=list(handle.socket.made or ()))
                    self._save(record)
                    log.info("Native worker %s is ready", deployment_id)
                elif time.time() - float(record["started_at"]) > float(record.get("timeout_s") or 300):
                    async with self._lock:
                        if self._handles.get(deployment_id) is not handle:
                            return
                        tail = workers.last_error(log_path)
                        record.update(state="failed",
                                      last_error=f"not ready after {record['timeout_s']} s" + (f": {tail}" if tail else ""))
                        self._save(record)  # before stopping: a status asked meanwhile says why
                        await self._stop_record(record, grace_s=self.cleanup_grace_s)
                        remove_key(self.paths.watermark_key(deployment_id))
                        record.update(stopped_at=time.time())
                        self._save(record)
                    await self._look_after_stop(deployment_id)
                    return
            workers.rotate_if_big(log_path)
            await asyncio.sleep(min(
                self._poll if record["state"] == "starting" else self._poll * 2.5,
                self.listener_check_interval_s / 2,
            ))

    async def native_worker_status(self, payload: dict[str, Any]) -> dict[str, Any]:
        deployment_id = check_id(payload.get("deployment_id"), "deployment_id")
        record = self._record(deployment_id)
        if record is None:
            return {"ok": True, "state": "stopped", "port": None}
        out = {"ok": True, **{k: record.get(k) for k in
                              ("state", "pid", "port", "ready_at", "exit_code", "last_error", "generation", "started_at")}}
        if "watermark_key_version" in record:
            out["watermark_key_version"] = record["watermark_key_version"]
        if record.get("outside_process"):
            out["outside_process"] = record["outside_process"]  # the stop was for another process of the account
        if record.get("state") in LIVE and deployment_id not in self._handles:
            out["state"] = "failed"  # nothing watches it: the agent never adopted it
            out["last_error"] = "the worker is not tracked by this agent"
        elif record.get("state") in LIVE and self._leader(record) is None:
            # Between two watcher passes: say it now; the watcher records it.
            handle = self._handles.get(deployment_id)
            out["state"] = "failed"
            out["exit_code"] = handle.popen.poll() if handle is not None and handle.popen is not None else None
            out["last_error"] = workers.last_error(Path(record["log_path"])) or "the worker exited"
        if record.get("stopped_by") == "listener":
            out["refused"] = "network_listener"  # the agent stopped it: it listened where it may not
        elif record.get("stopped_by") == "packet_filter":
            out["refused"] = "packet_filter"  # the agent stopped it: the packet-filter rule was not active
        elif record.get("log_path") and workers.refused_repository_code(Path(record["log_path"])):
            out["refused"] = "repository_code"  # only then: the model's files ask to run their own code
        return out

    async def _stop_record(self, record: dict[str, Any], *, grace_s: float) -> list[int]:
        handle = self._handles.get(record["deployment_id"])
        popen = handle.popen if handle is not None and handle.popen is not None and handle.popen.pid == record.get("pid") else None
        leader = self._leader(record)
        if leader is not None:
            record["family"] = procs.trim_family([*(record.get("family") or []), *procs.family_of(leader)])
        found = await asyncio.to_thread(procs.collect, record, leader)
        self._last_found = len(found)
        return await asyncio.to_thread(
            procs.stop_processes, found, grace_s=grace_s,
            reap=(lambda: popen.poll()) if popen is not None else None,
        )

    async def stop_native_worker(self, payload: dict[str, Any]) -> dict[str, Any]:
        try:
            return await self._stop_native_worker(payload)
        finally:
            # Without the manager lock, after every stop request (also one that found nothing to stop):
            # look at the rest of the account.
            await self._look_after_stop(check_id(payload.get("deployment_id"), "deployment_id"))

    async def _stop_native_worker(self, payload: dict[str, Any]) -> dict[str, Any]:
        deployment_id = check_id(payload.get("deployment_id"), "deployment_id")
        grace = float(payload.get("grace_s", 30) or 0)
        grace = min(max(grace, 0.0), 600.0)
        async with self._lock:
            record = self._record(deployment_id)
            try:
                if record is not None:
                    procs.validate(record)
            except procs.BadRecord:
                record = None
            if record is None:
                # No readable record: anything still carrying its marker goes.
                handle = self._handles.pop(deployment_id, None)
                if handle is not None and handle.watcher is not None:
                    handle.watcher.cancel()
                found = await asyncio.to_thread(procs.marked, uid=os.getuid(), prefix=f"{deployment_id}:")
                left = await self._stop_unrecorded(deployment_id, grace_s=grace) if found else []
                if left:
                    raise NativeError(f"processes {left} of {deployment_id} survived SIGKILL", code="stop_incomplete")
                remove_key(self.paths.watermark_key(deployment_id))
                corrupt = self.paths.worker_record(deployment_id)
                if corrupt.exists() or corrupt.is_symlink():
                    corrupt.rename(corrupt.with_name(f"{corrupt.name}.corrupt-{int(time.time())}"))
                if not found:
                    # Idempotent (C1): the force-delete cleanup stops what may be long gone.
                    return {"ok": True, "stopped": False, "reason": "not running", "exit_code": None}
                return {"ok": True, "stopped": True, "exit_code": None}
            was_live = record.get("state") in LIVE
            code = await self._stop_locked(deployment_id, record, grace_s=grace)
            ran = was_live or self._last_found > 0
        if not ran:
            return {"ok": True, "stopped": False, "reason": "not running", "exit_code": code}
        return {"ok": True, "stopped": True, "exit_code": code}

    async def _stop_locked(self, deployment_id: str, record: dict[str, Any], *, grace_s: float) -> int | None:
        handle = self._handles.get(deployment_id)
        if handle is not None and handle.watcher is not None:
            handle.watcher.cancel()
        survivors = await self._stop_record(record, grace_s=grace_s)
        self._handles.pop(deployment_id, None)
        if survivors:
            raise NativeError(f"processes {survivors} of {deployment_id} survived SIGKILL", code="stop_incomplete")
        for folder in (self.paths.tmp(deployment_id), self.paths.home(deployment_id)):
            clear_dir(folder)
        code = handle.popen.poll() if handle is not None and handle.popen is not None else record.get("exit_code")
        record.update(state="stopped", stopped_at=time.time(), exit_code=code)
        self._save(record)
        log.info("Stopped native worker %s (exit %s)", deployment_id, code)
        return code

    async def native_worker_logs(self, payload: dict[str, Any]) -> dict[str, Any]:
        deployment_id = check_id(payload.get("deployment_id"), "deployment_id")
        cursor = payload.get("cursor")
        lines, new_cursor = workers.read_logs(
            self.paths.log_file(deployment_id), tail=payload.get("tail") or 200,
            cursor=None if cursor in (None, "") else str(cursor),
        )
        return {"ok": True, "lines": lines, "cursor": new_cursor}

    # ── agent start and stop ──────────────────────────────────────

    async def _stop_unrecorded(self, deployment_id: str, *, grace_s: float) -> list[int]:
        found = await asyncio.to_thread(procs.marked, uid=os.getuid(), prefix=f"{deployment_id}:")
        if found:
            log.warning("Stopping %d process(es) of %s found by their marker, not by a record", len(found), deployment_id)
        return await asyncio.to_thread(procs.stop_processes, found, grace_s=grace_s)

    def _adoptable(self, record: dict[str, Any]) -> EngineSocket | str:
        """The socket of an engine that outlived the agent, or why the engine is not taken over."""
        path = self.paths.engine_socket(record["deployment_id"])
        if record.get("socket") is None:
            return "an earlier version of the agent started it on a network port"
        if record["socket"] != str(path):
            return "its socket is not where this agent puts it"
        unsafe = folder_problem(path.parent)
        if unsafe is not None:
            return unsafe
        made = record.get("socket_id")
        if not made and record.get("state") == "starting":
            found = EngineSocket(path)
            return (found.problem() if os.path.lexists(path) else None) or found
        if not (isinstance(made, list) and len(made) == 2 and all(type(n) is int for n in made)):
            return "its record does not say which socket it made"
        found = EngineSocket(path, (made[0], made[1]))
        return found.problem() or found

    async def reconcile(self) -> dict[str, list[str]]:
        """Adopt workers that outlived the agent; fail and clean up the rest."""
        adopted: list[str] = []
        failed: list[str] = []
        good, bad = self._scan()
        for path in bad:
            # Cannot be adopted without a record: no ownerless vLLM either.
            await self._stop_unrecorded(path.stem, grace_s=self.cleanup_grace_s)
            failed.append(path.stem)
        for record in good:
            if record.get("state") not in LIVE:
                continue
            deployment_id = record["deployment_id"]
            leader = procs.matching(record, uid=os.getuid())
            reason = "the agent restarted and the worker was gone or not the recorded process"
            if leader is not None:
                socket = self._adoptable(record)
                if isinstance(socket, EngineSocket):
                    self._watch(deployment_id, _Handle(None, int(record["port"]), socket))
                    adopted.append(deployment_id)
                    log.info("Adopted native worker %s (pid %s)", deployment_id, record.get("pid"))
                    continue
                reason = f"the agent restarted and ended the engine: {socket}"
            try:
                left = await asyncio.to_thread(
                    procs.stop_worker, record, leader, grace_s=self.cleanup_grace_s, uid=os.getuid(),
                )
            except procs.BadRecord as exc:
                log.error("Native worker record %s is malformed (%s); nothing signalled", deployment_id, exc)
                left = []
            record.update(state="failed", stopped_at=time.time(),
                          last_error=reason + (f"; {left} survived" if left else ""))
            self._save(record)
            failed.append(deployment_id)
            log.warning("Native worker %s was not adopted: %s", deployment_id, reason)
        if self._outside_check:
            # At the agent's start, with the adopted engines as families: one look. With no engine
            # there is no record to write to; what was found is kept (capabilities, the next start's refusal).
            try:
                await self._outside_pass(failed)
            except Exception:  # noqa: BLE001
                log.exception("The look at the account's other processes at start failed")
            self._start_idle_look()
        kept_keys = {self.paths.watermark_key(deployment_id) for deployment_id in adopted}
        for temp in self.paths.root.glob("t/*"):
            key_path = temp / "wm" / "key"
            if key_path not in kept_keys:
                remove_key(key_path)
        return {"adopted": adopted, "failed": failed}

    async def close(self) -> None:
        """Stop watching. Workers keep running: the next agent adopts them."""
        if self._idle_task is not None:
            self._idle_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._idle_task
        for handle in self._handles.values():
            if handle.watcher is not None:
                handle.watcher.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await handle.watcher
        self._handles.clear()
