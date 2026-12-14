"""Watermark key handling through the native worker commands."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import uuid
from dataclasses import dataclass
from pathlib import Path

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
    manifest["engines"]["vllm"] = getattr(request, "param", "0.35.0")
    manifest_path.write_text(json.dumps(manifest))
    image = carrier(tmp_path / "image.tar", layer_from_dir(source))
    models = tmp_path / "models"
    snapshot = models / "example"
    snapshot.mkdir(parents=True)
    (snapshot / "config.json").write_text("{}")
    # Keep the fake worker's IPC path within the native socket length limit.
    with tempfile.TemporaryDirectory(prefix="fn-wm-", dir="/tmp") as work:
        paths = NativePaths(Path(work) / "native")
        stage.stage_from_tar(
            image.tar, paths=paths, bundle_id=BUNDLE, config_digest=image.config_digest,
            layer_digest=image.layer_digest, size_bytes=image.size_bytes,
        )
        manager = NativeRuntimeManager(
            paths=paths, model_root=models, probe_metal=False, poll_interval=0.05,
            sandbox=sys.platform == "darwin",
        )
        manager.cleanup_grace_s = manager.restart_grace_s = 0.5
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
