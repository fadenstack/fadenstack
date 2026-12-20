"""Watermark key handling through the native worker commands."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import uuid
from dataclasses import dataclass, replace
from pathlib import Path

import psutil
import pytest
import pytest_asyncio

from faden_agent.native import NativeError, NativePaths
from faden_agent.native import proc, stage, worker
from faden_agent.native.manager import NativeRuntimeManager
from tests.native_fakes import build_runtime, carrier, layer_from_dir

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(sys.platform == "win32", reason="POSIX native worker"),
]
BUNDLE = "faden-native-vllm-metal"


def new_manager(paths: NativePaths, models: Path, *, poll_interval: float = 0.05) -> NativeRuntimeManager:
    manager = NativeRuntimeManager(
        paths=paths, model_root=models, probe_metal=False, poll_interval=poll_interval,
        sandbox=sys.platform == "darwin",
    )
    manager.cleanup_grace_s = manager.restart_grace_s = 0.5
    return manager


@dataclass
class Runtime:
    manager: NativeRuntimeManager
    snapshot: Path
    deployment_id: str
    port: int

    @property
    def paths(self) -> NativePaths:
        return self.manager.paths

    @property
    def key_path(self) -> Path:
        return self.paths.tmp(self.deployment_id) / "wm" / "key"

    def payload(self, **overrides) -> dict:
        return {
            "deployment_id": self.deployment_id, "generation": 1, "bundle_id": BUNDLE,
            "model": {"name": "example", "snapshot_path": str(self.snapshot)},
            "port": self.port, "gpu_memory_utilization": 0.5,
            "watermark_config": {
                "algorithm": "gumbel", "context_width": 4, "enforce": True,
                "key": 4242, "key_version": 2,
            },
            **overrides,
        }

    async def status(self) -> dict:
        return await self.manager.native_worker_status({"deployment_id": self.deployment_id})

    async def ready(self) -> dict:
        async with asyncio.timeout(30):
            while (status := await self.status())["state"] == "starting":
                await asyncio.sleep(0.02)
        assert status["state"] == "ready", status
        return status

    async def stop(self) -> dict:
        return await self.manager.stop_native_worker({"deployment_id": self.deployment_id, "grace_s": 0.5})

    async def wait_for_record(self, *, stopped: bool = False, **expected) -> dict:
        path = self.paths.worker_record(self.deployment_id)
        async with asyncio.timeout(30):
            while True:
                record = json.loads(path.read_text())
                if (not stopped or record.get("stopped_at") is not None) and all(
                    record.get(name) == value for name, value in expected.items()
                ):
                    return record
                await asyncio.sleep(0.02)


@pytest_asyncio.fixture
async def runtime(request, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    deployment_id = f"wm-{uuid.uuid4().hex}"
    marker = f"FADEN_NATIVE_WORKER_{deployment_id.replace('-', '_')}"
    monkeypatch.setattr(worker, "MARKER_ENV", marker)
    monkeypatch.setattr(proc, "MARKER_ENV", marker)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    source = tmp_path / "source"
    built = build_runtime(source)
    manifest_path = built / "RUNTIME-MANIFEST.json"
    manifest = json.loads(manifest_path.read_text())
    version = getattr(request, "param", "0.35.0")
    manifest["engines"]["vllm"] = "0.35.0" if version is None else version
    manifest_path.write_text(json.dumps(manifest))
    image = carrier(tmp_path / "image.tar", layer_from_dir(source))
    models = tmp_path / "models"
    snapshot = models / "example"
    snapshot.mkdir(parents=True)
    (snapshot / "config.json").write_text("{}")
    # Keep the fake worker's IPC path within the native socket length limit.
    with tempfile.TemporaryDirectory(prefix="fn-wm-", dir="/tmp") as work:
        paths = NativePaths(Path(work) / "native")
        staged = stage.stage_from_tar(
            image.tar, paths=paths, bundle_id=BUNDLE, config_digest=image.config_digest,
            layer_digest=image.layer_digest, size_bytes=image.size_bytes,
        )
        if version is None:
            # Current staging requires vLLM metadata. Model an existing runtime without it on disk.
            for path in (staged / stage.STAMP, staged / "runtime" / "RUNTIME-MANIFEST.json"):
                metadata = json.loads(path.read_text())
                del metadata["engines"]["vllm"]
                path.write_text(json.dumps(metadata))
        manager = new_manager(paths, models)
        try:
            yield Runtime(manager, snapshot, deployment_id, port)
        finally:
            await manager.stop_native_worker({"deployment_id": deployment_id, "grace_s": 0.5})
            await manager.close()


@pytest.mark.parametrize("runtime", ["0.34.0"], indirect=True)
async def test_old_runtime_refuses_watermark_before_start(runtime, monkeypatch) -> None:
    def unexpected_start(*args, **kwargs):
        pytest.fail("The old runtime reached process start")

    monkeypatch.setattr(subprocess, "Popen", unexpected_start)
    with pytest.raises(NativeError) as error:
        await runtime.manager.start_native_worker(runtime.payload())
    assert error.value.error_code == "watermark_unsupported"
    assert not runtime.key_path.parent.exists()
    assert not runtime.paths.worker_record(runtime.deployment_id).exists()


@pytest.mark.parametrize("runtime", [
    "0.35.0+cpu", "0.35.0.post1", "0.35.0.post1+cpu", "0.100.0", "1.0.0",
], indirect=True)
async def test_supported_runtime_versions_start_with_watermark(runtime) -> None:
    await runtime.manager.start_native_worker(runtime.payload())
    await runtime.ready()
    report = runtime.paths.home(runtime.deployment_id) / f"wm-{runtime.port}.json"
    assert json.loads(report.read_text()) == {"key_source": "file", "key": 4242}


@pytest.mark.parametrize("runtime", ["0.34.0+cpu", "0.9.0", "0.35.0rc1", None], indirect=True)
async def test_staged_runtime_without_supported_version_refuses_watermark(runtime, monkeypatch) -> None:
    def unexpected_start(*args, **kwargs):
        pytest.fail("A runtime without a supported vLLM version reached process start")

    monkeypatch.setattr(subprocess, "Popen", unexpected_start)
    with pytest.raises(NativeError) as error:
        await runtime.manager.start_native_worker(runtime.payload())
    assert error.value.error_code == "watermark_unsupported"
    assert not runtime.key_path.parent.exists()
    assert not runtime.paths.worker_record(runtime.deployment_id).exists()


@pytest.mark.parametrize(("field", "value"), [
    ("key", True), ("key", -1), ("key", 2**64), ("key", "4242"),
    ("key", "7391846205518374629"), ("key_version", 0), ("key_version", True),
    ("algorithm", "dual_key_gumbel"), ("context_width", True),
    ("context_width", 0), ("context_width", 65), ("enforce", 1),
    ("deduplicate_contexts", "turn"), ("deduplicate_contexts_max_history", 0),
    ("deduplicate_contexts_max_history", True), ("unknown", "7391846205518374629"),
])
async def test_bad_watermark_field_is_refused_without_its_value(runtime, monkeypatch, field, value) -> None:
    def unexpected_start(*args, **kwargs):
        pytest.fail("An invalid watermark reached process start")

    monkeypatch.setattr(subprocess, "Popen", unexpected_start)
    payload = runtime.payload()
    payload["watermark_config"].update({field: value})
    with pytest.raises(NativeError) as error:
        await runtime.manager.start_native_worker(payload)
    message = str(error.value)
    assert f"watermark_config.{field}" in message if field != "unknown" else "unexpected field" in message
    assert "4242" not in message and "7391846205518374629" not in message


async def test_backend_extra_args_cannot_supply_a_watermark(runtime) -> None:
    with pytest.raises(NativeError, match=r"^extra_args: '--watermark-config' is not allowed"):
        await runtime.manager.start_native_worker(runtime.payload(extra_args=["--watermark-config", "{}"]))


async def test_worker_reads_private_file_and_key_is_absent_from_outputs(runtime, caplog) -> None:
    caplog.set_level(logging.DEBUG)
    payload = runtime.payload()
    payload["watermark_config"].update(deduplicate_contexts="single_turn", deduplicate_contexts_max_history=None)
    await runtime.manager.start_native_worker(payload)
    await runtime.ready()
    report = runtime.paths.home(runtime.deployment_id) / f"wm-{runtime.port}.json"
    assert json.loads(report.read_text()) == {"key_source": "file", "key": 4242}
    key_path = runtime.paths.watermark_key(runtime.deployment_id)
    assert key_path == runtime.key_path
    info = key_path.lstat()
    assert stat.S_ISREG(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o600
    assert info.st_uid == os.getuid()
    assert stat.S_IMODE(key_path.parent.stat().st_mode) == 0o700
    assert key_path.read_text() == "4242\n"
    record_path = runtime.paths.worker_record(runtime.deployment_id)
    args = json.loads(record_path.read_text())["argv"]
    assert args[args.index("--watermark-config") + 1] == (
        '{"algorithm":"gumbel","context_width":4,"deduplicate_contexts":"single_turn",'
        '"deduplicate_contexts_max_history":null,"enforce":true,"key_file":'
        + json.dumps(str(key_path)) + "}"
    )
    await runtime.stop()

    payload["watermark_config"]["key"] = 7391846205518374629
    started = await runtime.manager.start_native_worker(payload)
    status = await runtime.ready()
    assert json.loads(report.read_text()) == {"key_source": "file", "key": 7391846205518374629}
    record_text = record_path.read_text()
    env_text = (runtime.paths.home(runtime.deployment_id) / f"env-{runtime.port}.json").read_text()
    logs = await runtime.manager.native_worker_logs({"deployment_id": runtime.deployment_id})
    assert "Started native worker" in caplog.text
    for output in (record_text, json.loads(record_text)["argv"], env_text, logs, started, status, caplog.text):
        assert "7391846205518374629" not in str(output)


async def test_key_is_created_private_and_synced_without_following_symlink(runtime, tmp_path, monkeypatch) -> None:
    target = tmp_path / "keep"
    target.write_text("keep")
    runtime.key_path.parent.mkdir(parents=True)
    runtime.key_path.symlink_to(target)
    opened_modes = []
    synced_modes = []
    real_open = os.open
    real_fsync = os.fsync

    def key_stat(fd):
        info = os.fstat(fd)
        try:
            path_info = runtime.key_path.lstat()
        except FileNotFoundError:
            return None
        if os.path.samestat(info, path_info):
            return info
        return None

    def observed_open(path, flags, mode=0o777, *, dir_fd=None):
        fd = real_open(path, flags, mode, dir_fd=dir_fd)
        if (info := key_stat(fd)) is not None:
            opened_modes.append(stat.S_IMODE(info.st_mode))
        return fd

    def observed_fsync(fd):
        if (info := key_stat(fd)) is not None:
            synced_modes.append(stat.S_IMODE(info.st_mode))
        return real_fsync(fd)

    monkeypatch.setattr(os, "open", observed_open)
    monkeypatch.setattr(os, "fsync", observed_fsync)
    mask = os.umask(0)
    try:
        await runtime.manager.start_native_worker(runtime.payload())
    finally:
        os.umask(mask)
    await runtime.ready()
    assert opened_modes == [0o600]
    assert synced_modes == [0o600]
    assert target.read_text() == "keep"
    assert stat.S_ISREG(runtime.key_path.lstat().st_mode)


async def test_key_version_is_part_of_worker_identity_and_reported(runtime) -> None:
    payload = runtime.payload()
    started = await runtime.manager.start_native_worker(payload)
    await runtime.ready()
    record_path = runtime.paths.worker_record(runtime.deployment_id)
    original = json.loads(record_path.read_text())
    kept = await runtime.manager.start_native_worker(payload)
    assert kept["existing"] is True and kept["pid"] == started["pid"]
    assert kept["watermark_key_version"] == 2
    assert started["watermark_key_version"] == 2
    assert original["watermark_key_version"] == 2
    assert (await runtime.status())["watermark_key_version"] == 2

    payload["watermark_config"].update(key=4243, key_version=3)
    restarted = await runtime.manager.start_native_worker(payload)
    assert restarted["pid"] != started["pid"]
    assert restarted["watermark_key_version"] == 3
    assert (await runtime.ready())["watermark_key_version"] == 3
    updated = json.loads(record_path.read_text())
    assert updated["generation"] == original["generation"]
    assert updated["argv"] == original["argv"]
    assert updated["watermark_key_version"] == 3
    assert json.loads((runtime.paths.home(runtime.deployment_id) / f"wm-{runtime.port}.json").read_text()) == {
        "key_source": "file", "key": 4243,
    }


async def test_worker_without_watermark_omits_key_version(runtime) -> None:
    payload = runtime.payload()
    del payload["watermark_config"]
    started = await runtime.manager.start_native_worker(payload)
    status = await runtime.ready()
    kept = await runtime.manager.start_native_worker(payload)
    assert kept["existing"] is True
    record = json.loads(runtime.paths.worker_record(runtime.deployment_id).read_text())
    for output in (started, status, kept, record):
        assert "watermark_key_version" not in output


async def test_empty_payload_environment_has_base_identity(runtime) -> None:
    await runtime.manager.start_native_worker(runtime.payload(env={}))
    await runtime.ready()  # else the teardown stops the engine before it starts its children, which then outlive it
    record = json.loads(runtime.paths.worker_record(runtime.deployment_id).read_text())
    assert record["env_sha256"] == "sha256:44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a"


@pytest.mark.skipif(
    sys.platform != "darwin",
    reason="macOS only (Linux psutil reports an exited, unreaped worker as AccessDenied; native workers run only on macOS); runs in the Mac gate",
)
async def test_worker_exit_removes_key(runtime, monkeypatch) -> None:
    monkeypatch.setattr(worker, "ENV_ALLOWED", worker.ENV_ALLOWED | {"VLLM_FAKE_MODE"})
    await runtime.manager.start_native_worker(runtime.payload(env={"VLLM_FAKE_MODE": "exit"}))
    await runtime.wait_for_record(state="failed", exit_code=3)
    assert not runtime.key_path.exists()


@pytest.mark.parametrize("immutable", [
    False, pytest.param(True, marks=pytest.mark.skipif(sys.platform != "darwin", reason="macOS file flag")),
])
async def test_worker_exit_records_failure_with_directory_at_key_path(runtime, immutable) -> None:
    started = await runtime.manager.start_native_worker(runtime.payload())
    await runtime.ready()
    runtime.key_path.unlink()
    runtime.key_path.mkdir()
    entry = runtime.key_path / "leftover"
    entry.touch()
    if immutable:
        os.chflags(entry, stat.UF_IMMUTABLE)
    try:
        os.kill(started["pid"], signal.SIGTERM)
        await runtime.wait_for_record(state="failed")
        assert runtime.key_path.exists() is immutable
    finally:
        if immutable:
            os.chflags(entry, 0)


async def test_stop_removes_key(runtime) -> None:
    await runtime.manager.start_native_worker(runtime.payload())
    await runtime.ready()
    assert runtime.key_path.is_file()
    assert (await runtime.stop())["stopped"] is True
    assert not runtime.key_path.exists()


async def test_stop_keeps_key_while_child_ignoring_sigterm_is_alive(runtime, monkeypatch) -> None:
    await runtime.manager.start_native_worker(runtime.payload())
    await runtime.ready()
    children = (runtime.paths.home(runtime.deployment_id) / f"kids-{runtime.port}.txt").read_text().split()
    stubborn = psutil.Process(int(children[0]))
    term_sent = asyncio.Event()
    loop = asyncio.get_running_loop()
    real_signal = psutil.Process.send_signal

    def observe_signal(process, sig):
        real_signal(process, sig)
        if process.pid == stubborn.pid and sig == signal.SIGTERM:
            loop.call_soon_threadsafe(term_sent.set)

    monkeypatch.setattr(psutil.Process, "send_signal", observe_signal)
    stopping = asyncio.create_task(runtime.manager.stop_native_worker({
        "deployment_id": runtime.deployment_id, "grace_s": 2,
    }))
    try:
        await asyncio.wait_for(term_sent.wait(), timeout=10)
        assert not stopping.done()
        assert stubborn.is_running() and stubborn.status() != psutil.STATUS_ZOMBIE
        assert runtime.key_path.is_file()
    finally:
        stopped = await stopping
    assert stopped["stopped"] is True
    assert not runtime.key_path.exists()


@pytest.mark.parametrize("watermarked", [False, True])
async def test_stop_removes_directory_at_key_path(runtime, watermarked) -> None:
    payload = runtime.payload()
    if not watermarked:
        del payload["watermark_config"]
    await runtime.manager.start_native_worker(payload)
    await runtime.ready()
    runtime.key_path.unlink(missing_ok=True)
    runtime.key_path.mkdir(parents=True)
    (runtime.key_path / "leftover").touch()

    assert (await runtime.stop())["stopped"] is True
    await runtime.wait_for_record(state="stopped", stopped=True)
    assert not runtime.key_path.exists()


@pytest.mark.parametrize("watermarked", [False, True])
async def test_stop_clears_key_in_mode_zero_directory(runtime, watermarked) -> None:
    payload = runtime.payload()
    if not watermarked:
        del payload["watermark_config"]
    await runtime.manager.start_native_worker(payload)
    await runtime.ready()
    wm_dir = runtime.key_path.parent
    wm_dir.mkdir(exist_ok=True)
    runtime.key_path.touch()
    wm_dir.chmod(0)
    try:
        assert (await runtime.stop())["stopped"] is True
        await runtime.wait_for_record(state="stopped", stopped=True)
        assert not runtime.key_path.exists()
    finally:
        if wm_dir.exists():
            wm_dir.chmod(0o700)


@pytest.mark.skipif(sys.platform != "darwin", reason="uses the macOS immutable file flag")
async def test_stop_warns_once_if_key_cannot_be_removed(runtime, caplog) -> None:
    payload = runtime.payload()
    payload["watermark_config"]["key"] = 7391846205518374629
    await runtime.manager.start_native_worker(payload)
    await runtime.ready()
    os.chflags(runtime.key_path, stat.UF_IMMUTABLE)
    try:
        assert (await runtime.stop())["stopped"] is True
        await runtime.wait_for_record(state="stopped", stopped=True)
        assert runtime.key_path.is_file()
        warnings = [record.message for record in caplog.records if record.levelno == logging.WARNING]
        assert len(warnings) == 1
        assert str(runtime.key_path) in warnings[0]
        assert "Operation not permitted" in warnings[0]
        assert "7391846205518374629" not in warnings[0]
    finally:
        os.chflags(runtime.key_path, 0)


async def test_readiness_timeout_removes_key(runtime, monkeypatch) -> None:
    monkeypatch.setattr(worker, "ENV_ALLOWED", worker.ENV_ALLOWED | {"VLLM_FAKE_MODE"})
    monkeypatch.setattr(worker, "START_TIMEOUT_RANGE", (1, 3600))
    payload = runtime.payload(env={"VLLM_FAKE_MODE": "never"}, start_timeout_s=1)
    await runtime.manager.start_native_worker(payload)
    assert runtime.key_path.is_file()
    failed = await runtime.wait_for_record(state="failed", stopped=True)
    assert failed["last_error"].startswith("not ready after 1 s")
    assert not runtime.key_path.exists()


async def test_stop_with_corrupt_record_removes_key(runtime) -> None:
    await runtime.manager.start_native_worker(runtime.payload())
    await runtime.ready()
    runtime.paths.worker_record(runtime.deployment_id).write_text("{")
    assert (await runtime.stop())["stopped"] is True
    assert not runtime.key_path.exists()


async def test_stop_with_corrupt_record_removes_key_after_engine_exits(runtime, monkeypatch) -> None:
    monkeypatch.setattr(worker, "ENV_ALLOWED", worker.ENV_ALLOWED | {"VLLM_FAKE_MODE"})
    manager = new_manager(runtime.paths, runtime.snapshot.parent, poll_interval=60)
    runtime = replace(runtime, manager=manager)
    try:
        started = await manager.start_native_worker(runtime.payload(env={"VLLM_FAKE_MODE": "exit"}))
        leader = psutil.Process(started["pid"])
        await asyncio.to_thread(leader.wait, timeout=5)
        assert runtime.key_path.is_file()
        runtime.paths.worker_record(runtime.deployment_id).write_text("{")
        assert (await runtime.stop())["stopped"] is False
        assert not runtime.key_path.exists()
    finally:
        await manager.close()


async def test_new_generation_without_watermark_removes_previous_key(runtime) -> None:
    first = await runtime.manager.start_native_worker(runtime.payload())
    await runtime.ready()
    assert runtime.key_path.is_file()
    replacement = runtime.payload(generation=2)
    del replacement["watermark_config"]
    started = await runtime.manager.start_native_worker(replacement)
    assert started["pid"] != first["pid"]
    assert not runtime.key_path.exists()
    assert (await runtime.ready())["generation"] == 2


async def test_restart_removes_old_key_even_when_replacement_port_is_busy(runtime) -> None:
    await runtime.manager.start_native_worker(runtime.payload())
    await runtime.ready()
    assert runtime.key_path.is_file()
    with socket.socket() as busy:
        busy.bind(("127.0.0.1", 0))
        busy.listen()
        with pytest.raises(NativeError) as error:
            await runtime.manager.start_native_worker(runtime.payload(generation=2, port=busy.getsockname()[1]))
    assert error.value.error_code == "port_in_use"
    await runtime.wait_for_record(state="stopped", stopped=True)
    assert not runtime.key_path.exists()


async def test_unwatermarked_start_clears_previous_key_before_watcher_runs(runtime, monkeypatch) -> None:
    monkeypatch.setattr(worker, "ENV_ALLOWED", worker.ENV_ALLOWED | {"VLLM_FAKE_MODE"})
    manager = new_manager(runtime.paths, runtime.snapshot.parent, poll_interval=60)
    runtime = replace(runtime, manager=manager)
    try:
        first = await manager.start_native_worker(runtime.payload(env={"VLLM_FAKE_MODE": "exit"}))
        leader = psutil.Process(first["pid"])
        await asyncio.to_thread(leader.wait, timeout=5)
        assert runtime.key_path.is_file()
        payload = runtime.payload(generation=2)
        del payload["watermark_config"]

        started = await manager.start_native_worker(payload)
        assert started["pid"] != first["pid"]
        status = await runtime.status()
        assert status["generation"] == 2 and status["state"] in {"starting", "ready"}
        assert not runtime.key_path.parent.exists()
    finally:
        await runtime.stop()
        await manager.close()


async def test_start_and_stop_do_not_follow_watermark_directory_link(runtime, tmp_path) -> None:
    target = tmp_path / "other-wm"
    target.mkdir()
    target.chmod(0o755)
    (target / "key").write_text("keep")
    wm_dir = runtime.key_path.parent
    wm_dir.parent.mkdir(parents=True)
    wm_dir.symlink_to(target, target_is_directory=True)

    await runtime.manager.start_native_worker(runtime.payload())
    await runtime.ready()
    assert (target / "key").read_text() == "keep"
    assert stat.S_IMODE(target.stat().st_mode) == 0o755
    assert stat.S_ISDIR(wm_dir.lstat().st_mode)
    assert stat.S_IMODE(wm_dir.stat().st_mode) == 0o700
    assert (await runtime.manager.start_native_worker(runtime.payload()))["existing"] is True
    assert runtime.key_path.read_text() == "4242\n"

    runtime.key_path.unlink()
    wm_dir.rmdir()
    wm_dir.symlink_to(target, target_is_directory=True)
    assert (await runtime.stop())["stopped"] is True
    assert (target / "key").read_text() == "keep"
    assert stat.S_IMODE(target.stat().st_mode) == 0o755


async def test_watermarked_start_recreates_wm_with_directory_at_key_path(runtime) -> None:
    runtime.key_path.mkdir(parents=True)
    (runtime.key_path / "leftover").touch()
    other = runtime.key_path.parent / "other"
    other.touch()

    await runtime.manager.start_native_worker(runtime.payload())
    await runtime.ready()
    assert runtime.key_path.read_text() == "4242\n"
    assert not other.exists()


async def test_watermarked_start_replaces_worker_temp_link(runtime, tmp_path) -> None:
    target = tmp_path / "other-temp"
    target.mkdir()
    (target / "keep").write_text("keep")
    target.chmod(0o755)
    temp = runtime.paths.tmp(runtime.deployment_id)
    temp.parent.mkdir()
    temp.symlink_to(target, target_is_directory=True)

    await runtime.manager.start_native_worker(runtime.payload())
    await runtime.ready()
    info = temp.lstat()
    assert stat.S_ISDIR(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o700
    assert runtime.key_path.read_text() == "4242\n"
    assert [entry.name for entry in target.iterdir()] == ["keep"]
    assert (target / "keep").read_text() == "keep"
    assert stat.S_IMODE(target.stat().st_mode) == 0o755


@pytest.mark.skipif(sys.platform != "darwin", reason="uses the macOS immutable file flag")
@pytest.mark.parametrize("watermarked", [False, True])
async def test_start_with_immutable_leftover(runtime, watermarked, monkeypatch) -> None:
    runtime.key_path.parent.mkdir(parents=True)
    runtime.key_path.touch()
    os.chflags(runtime.key_path, stat.UF_IMMUTABLE)
    payload = runtime.payload()
    if not watermarked:
        del payload["watermark_config"]

    def unexpected_start(*args, **kwargs):
        pytest.fail("A start with uncleared leftovers reached process start")

    try:
        with monkeypatch.context() as patch:
            patch.setattr(subprocess, "Popen", unexpected_start)
            with pytest.raises(NativeError, match=str(runtime.key_path.parent)):
                await runtime.manager.start_native_worker(payload)
        assert not runtime.paths.worker_record(runtime.deployment_id).exists()
    finally:
        os.chflags(runtime.key_path, 0)

    await runtime.manager.start_native_worker(payload)
    await runtime.ready()


async def test_start_replaces_key_link_placed_during_directory_creation(runtime, tmp_path, monkeypatch) -> None:
    target = tmp_path / "keep"
    target.write_text("keep")
    real_mkdir = os.mkdir

    def mkdir_with_leftover(path, mode=0o777, *, dir_fd=None):
        real_mkdir(path, mode, dir_fd=dir_fd)
        if path == runtime.key_path.parent:
            runtime.key_path.symlink_to(target)

    monkeypatch.setattr(os, "mkdir", mkdir_with_leftover)
    await runtime.manager.start_native_worker(runtime.payload())
    await runtime.ready()
    assert target.read_text() == "keep"
    assert stat.S_ISREG(runtime.key_path.lstat().st_mode)


async def test_spawn_failure_removes_key(runtime, monkeypatch) -> None:
    def fail_spawn(*args, **kwargs):
        assert runtime.key_path.is_file()
        raise OSError("engine could not start")

    monkeypatch.setattr(subprocess, "Popen", fail_spawn)
    with pytest.raises(OSError, match="engine could not start"):
        await runtime.manager.start_native_worker(runtime.payload())
    assert not runtime.key_path.exists()
    assert not runtime.paths.worker_record(runtime.deployment_id).exists()


async def test_record_write_failure_removes_key_and_stops_spawned_worker(runtime, monkeypatch) -> None:
    record_path = runtime.paths.worker_record(runtime.deployment_id)
    real_replace = os.replace
    real_popen = subprocess.Popen
    spawned = []

    def observe_spawn(*args, **kwargs):
        child = real_popen(*args, **kwargs)
        spawned.append(child)
        return child

    def fail_record_write(source, target, **kwargs):
        if target == record_path:
            raise OSError("worker record could not be saved")
        real_replace(source, target, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", observe_spawn)
    monkeypatch.setattr(os, "replace", fail_record_write)
    with pytest.raises(OSError, match="worker record could not be saved"):
        await runtime.manager.start_native_worker(runtime.payload())
    assert len(spawned) == 1
    assert spawned[0].poll() is not None
    assert not runtime.key_path.exists()
    assert not record_path.exists()


async def test_reconcile_removes_dead_workers_key(runtime) -> None:
    started = await runtime.manager.start_native_worker(runtime.payload())
    await runtime.ready()
    await runtime.manager.close()
    leader = psutil.Process(started["pid"])
    os.killpg(started["pid"], signal.SIGKILL)
    await asyncio.to_thread(leader.wait, timeout=5)
    assert runtime.key_path.is_file()
    second = new_manager(runtime.paths, runtime.snapshot.parent)
    try:
        assert await second.reconcile() == {"adopted": [], "failed": [runtime.deployment_id]}
        assert not runtime.key_path.exists()
    finally:
        await second.close()


async def test_reconcile_sweeps_leftover_key_and_preserves_adopted_key(runtime) -> None:
    started = await runtime.manager.start_native_worker(runtime.payload())
    await runtime.ready()
    await runtime.manager.close()
    leftover = runtime.paths.tmp("leftover") / "wm" / "key"
    leftover.parent.mkdir(parents=True)
    leftover.write_text("4243\n")
    second = new_manager(runtime.paths, runtime.snapshot.parent)
    try:
        assert await second.reconcile() == {"adopted": [runtime.deployment_id], "failed": []}
        assert not leftover.exists()
        assert runtime.key_path.read_text() == "4242\n"
        status = await second.native_worker_status({"deployment_id": runtime.deployment_id})
        assert status["pid"] == started["pid"] and status["watermark_key_version"] == 2
    finally:
        await second.close()


@pytest.mark.parametrize("immutable", [
    False, pytest.param(True, marks=pytest.mark.skipif(sys.platform != "darwin", reason="macOS file flag")),
])
async def test_reconcile_sweeps_leftovers_beside_directory_at_key_path(runtime, immutable) -> None:
    runtime.key_path.mkdir(parents=True)
    entry = runtime.key_path / "leftover"
    entry.touch()
    ordinary = runtime.paths.watermark_key("ordinary")
    ordinary.parent.mkdir(parents=True)
    ordinary.touch()
    unreadable = runtime.paths.watermark_key("unreadable")
    unreadable.parent.mkdir(parents=True)
    unreadable.touch()
    unreadable.parent.chmod(0)
    if immutable:
        os.chflags(entry, stat.UF_IMMUTABLE)
    try:
        assert await runtime.manager.reconcile() == {"adopted": [], "failed": []}
        assert runtime.key_path.exists() is immutable
        assert not ordinary.exists()
        assert stat.S_IMODE(unreadable.parent.stat().st_mode) == 0o700
        assert not unreadable.exists()
    finally:
        unreadable.parent.chmod(0o700)
        if immutable:
            os.chflags(entry, 0)


@pytest.mark.parametrize("watermarked", [False, True])
async def test_engine_gloo_uses_loopback(runtime, watermarked) -> None:
    payload = runtime.payload(env={"VLLM_LOGGING_LEVEL": "INFO"})
    if not watermarked:
        del payload["watermark_config"]
    await runtime.manager.start_native_worker(payload)
    await runtime.ready()
    env = json.loads((runtime.paths.home(runtime.deployment_id) / f"env-{runtime.port}.json").read_text())
    assert env["GLOO_SOCKET_IFNAME"] == "lo0"
    assert env["VLLM_LOGGING_LEVEL"] == "INFO"


async def test_backend_env_cannot_override_gloo_interface(runtime) -> None:
    with pytest.raises(NativeError, match=r"^env: 'GLOO_SOCKET_IFNAME' is not allowed"):
        await runtime.manager.start_native_worker(runtime.payload(env={"GLOO_SOCKET_IFNAME": "en0"}))


async def test_worker_environment_forces_loopback_over_spec_settings(runtime) -> None:
    spec = worker.parse_spec(runtime.payload(), model_root=runtime.snapshot.parent)
    spec.env = {"GLOO_SOCKET_IFNAME": "en0", "VLLM_LOGGING_LEVEL": "INFO"}

    env = worker.environment(spec, runtime.paths, runtime.paths.root / "venv")

    assert env["GLOO_SOCKET_IFNAME"] == "lo0"
    assert env["VLLM_LOGGING_LEVEL"] == "INFO"
