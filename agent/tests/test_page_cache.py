"""Letting go of model files' page cache where the accelerator shares system memory (page_cache.py)."""

from __future__ import annotations

import itertools
import os
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from faden_agent import page_cache
from faden_agent.dispatcher import CommandDispatcher
from faden_agent.event_buffer import EventBuffer
from faden_agent.gpu import GpuDevice, GpuSnapshot, nvidia
from faden_agent.page_cache import PageCacheRelease, Released, release
from faden_agent.policy_guard import PolicyViolationError
from faden_agent.state_store import StateStore


def _write(path: Path, size: int) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    return path


@pytest.fixture()
def tree(tmp_path: Path) -> dict[str, Path]:
    """A model store and a Hugging Face cache; every file has its own size, so a size names the file."""
    store = tmp_path / "store"
    hf = tmp_path / "hf"
    a = _write(store / "models--org--a" / "blobs" / "aaa", 3)
    _write(store / "models--org--a" / "blobs" / "bbb", 5)
    _write(hf / "models--x--y" / "blobs" / "ddd", 7)
    # A blob adopted from the Hugging Face cache by hard link (model_puller.adopt_blob): the same file twice.
    os.link(a, store / "models--org--a" / "blobs" / "aaa-adopted")
    return {"store": store, "hf": hf, "a": a}


@pytest.fixture()
def advised(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Act as Linux; record the size of each file the kernel is advised about."""
    sizes: list[int] = []
    monkeypatch.setattr(page_cache, "supported", lambda: True)
    monkeypatch.setattr(page_cache, "_fadvise", lambda fd: sizes.append(os.fstat(fd).st_size))
    return sizes


# -- release ------------------------------------------------------------------


def test_release_advises_every_regular_file_once(tree: dict[str, Path], advised: list[int]) -> None:
    out = release([tree["store"], tree["hf"]])
    assert sorted(advised) == [3, 5, 7]
    assert (out.files, out.bytes, out.errors, out.truncated) == (3, 15, 0, False)


def test_release_does_not_follow_links(tree: dict[str, Path], advised: list[int], tmp_path: Path) -> None:
    outside = _write(tmp_path / "elsewhere" / "big", 11)
    snapshot = tree["store"] / "models--org--a" / "snapshots" / "main"
    snapshot.mkdir(parents=True)
    try:
        os.symlink(tree["a"], snapshot / "config.json")
        os.symlink(outside, snapshot / "outside.bin")
        os.symlink(outside.parent, tree["store"] / "linked-folder", target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("this system does not let the test make links")
    out = release([tree["store"]])
    assert sorted(advised) == [3, 5]
    assert out.skipped == 2  # the two file links; the folder link is not walked


def test_release_does_nothing_where_unsupported(tree: dict[str, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(page_cache, "supported", lambda: False)
    called = MagicMock()
    monkeypatch.setattr(page_cache, "_fadvise", called)
    assert release([tree["store"]]) == Released()
    called.assert_not_called()


def test_release_stops_at_the_time_limit(tree: dict[str, Path], advised: list[int]) -> None:
    ticks = iter([0.0, 0.0, 99.0, 99.0, 99.0])
    out = release([tree["store"]], time_limit_sec=20, clock=lambda: next(ticks))
    assert out.truncated is True
    assert len(advised) == 1


def test_release_counts_a_failure_and_goes_on(
    tree: dict[str, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(page_cache, "supported", lambda: True)
    sizes: list[int] = []

    def fadvise(fd: int) -> None:
        size = os.fstat(fd).st_size
        if size == 5:
            raise OSError("not allowed")
        sizes.append(size)

    monkeypatch.setattr(page_cache, "_fadvise", fadvise)
    out = release([tree["store"], tree["hf"]])
    assert sorted(sizes) == [3, 7]
    assert (out.files, out.errors) == (2, 1)


def test_release_ignores_a_missing_root(tmp_path: Path, advised: list[int]) -> None:
    assert release([tmp_path / "not-there"]).files == 0
    assert advised == []


# -- PageCacheRelease -----------------------------------------------------------


def _collector(*snapshots: GpuSnapshot) -> MagicMock:
    collector = MagicMock()
    collector.snapshot = AsyncMock(side_effect=list(snapshots))
    return collector


def _snapshot(*, unified: bool, count: int = 1) -> GpuSnapshot:
    return GpuSnapshot(count=count, devices=[GpuDevice(vendor="any")] * count, unified_memory=unified)


@pytest.fixture()
def released(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    """Act as Linux; record the roots each release gets, without touching files."""
    monkeypatch.setattr(page_cache, "supported", lambda: True)
    fake = MagicMock(return_value=Released(files=1, bytes=1))
    monkeypatch.setattr(page_cache, "release", fake)
    return fake


@pytest.mark.asyncio()
async def test_a_machine_with_its_own_accelerator_memory_keeps_its_cache(
    tree: dict[str, Path], released: MagicMock,
) -> None:
    guard = PageCacheRelease(store_root=tree["store"], gpu_collector=_collector(_snapshot(unified=False)))
    assert await guard.before_start("a model start") is None
    released.assert_not_called()


@pytest.mark.asyncio()
async def test_unified_memory_releases_the_store_and_the_hugging_face_cache(
    tree: dict[str, Path], released: MagicMock,
) -> None:
    guard = PageCacheRelease(
        store_root=tree["store"], other_roots=(tree["hf"], None), gpu_collector=_collector(_snapshot(unified=True)),
    )
    assert await guard.before_start("a model start") == Released(files=1, bytes=1)
    released.assert_called_once_with((tree["store"], tree["hf"]))


@pytest.mark.asyncio()
async def test_no_accelerator_seen_yet_is_asked_again(tree: dict[str, Path], released: MagicMock) -> None:
    collector = _collector(_snapshot(unified=True, count=0), _snapshot(unified=True))
    guard = PageCacheRelease(store_root=tree["store"], gpu_collector=collector)
    assert await guard.before_start("a model start") is None
    assert await guard.before_start("a model start") is not None
    assert await guard.before_start("a model start") is not None
    assert collector.snapshot.await_count == 2  # the answer is kept once an accelerator was seen
    assert released.call_count == 2


@pytest.mark.asyncio()
async def test_after_sync_releases_only_that_model_folder_in_the_store(
    tree: dict[str, Path], released: MagicMock,
) -> None:
    guard = PageCacheRelease(
        store_root=tree["store"], other_roots=(tree["hf"],), gpu_collector=_collector(_snapshot(unified=True)),
    )
    assert await guard.after_sync("models--org--a") is not None
    released.assert_called_once_with((tree["store"] / "models--org--a",))
    for bad in ("../escape", "a/b", "a\\b", "..", ".", "", "  ", None, 3):
        assert await guard.after_sync(bad) is None
    assert released.call_count == 1


@pytest.mark.asyncio()
async def test_a_failed_release_never_fails_the_command(
    tree: dict[str, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(page_cache, "supported", lambda: True)
    monkeypatch.setattr(page_cache, "release", MagicMock(side_effect=RuntimeError("boom")))
    guard = PageCacheRelease(store_root=tree["store"], gpu_collector=_collector(_snapshot(unified=True)))
    assert await guard.before_start("a model start") is None


@pytest.mark.asyncio()
async def test_an_unsupported_system_does_not_even_ask_the_driver(
    tree: dict[str, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(page_cache, "supported", lambda: False)
    collector = _collector(_snapshot(unified=True))
    guard = PageCacheRelease(store_root=tree["store"], gpu_collector=collector)
    assert await guard.before_start("a model start") is None
    collector.snapshot.assert_not_awaited()


# -- the dispatcher -------------------------------------------------------------


@pytest.fixture()
def wired(tmp_path: Path) -> dict[str, Any]:
    order: list[str] = []
    guard = MagicMock()
    guard.before_start = AsyncMock(side_effect=lambda what: order.append(f"release:{what}"))
    guard.after_sync = AsyncMock(side_effect=lambda name: order.append(f"after_sync:{name}"))
    ray = MagicMock()
    ray.run_serve_app = AsyncMock(side_effect=lambda payload: order.append("run") or {"deployed": True})
    ray.scale_serve_app = AsyncMock(side_effect=lambda payload: order.append("scale") or {"scaled": True})
    runtime = MagicMock()
    runtime.sync_model = AsyncMock(
        side_effect=lambda payload, emit_progress=None: order.append("sync") or {"model_dir_name": "models--o--m"},
    )
    runtime.deploy_workload = AsyncMock(
        side_effect=lambda payload, emit_progress=None: order.append("deploy") or {"runtime_id": "r1"},
    )
    policy = MagicMock()
    dispatcher = CommandDispatcher(
        state_store=StateStore(tmp_path / "state.json"),
        runtime_manager=runtime,
        policy_guard=policy,
        events=EventBuffer(),
        ray_manager=ray,
        page_cache=guard,
    )
    return {"dispatcher": dispatcher, "order": order, "guard": guard, "policy": policy}


_ids = itertools.count(1)


async def _run(dispatcher: CommandDispatcher, command_type: str, payload: dict[str, Any]) -> dict[str, Any]:
    command = {"id": f"cmd-{next(_ids)}", "command_type": command_type, "payload": payload}
    return await dispatcher.handle(command, AsyncMock())


@pytest.mark.asyncio()
async def test_the_cache_is_released_before_a_model_starts(wired: dict[str, Any]) -> None:
    assert (await _run(wired["dispatcher"], "run_serve_app", {"app_name": "m"}))["success"] is True
    assert (await _run(wired["dispatcher"], "scale_serve_app", {"app_name": "m", "replicas": 2}))["success"] is True
    assert wired["order"] == ["release:a model start", "run", "release:a copy count change", "scale"]


@pytest.mark.asyncio()
async def test_the_synced_model_folder_is_released_after_the_sync(wired: dict[str, Any]) -> None:
    result = await _run(wired["dispatcher"], "sync_model", {"model_sync": {}})
    assert result["result"] == {"model_dir_name": "models--o--m"}
    assert wired["order"] == ["sync", "after_sync:models--o--m"]


@pytest.mark.asyncio()
async def test_a_workload_start_releases_after_the_image_check(wired: dict[str, Any]) -> None:
    assert (await _run(wired["dispatcher"], "deploy_workload", {"image": "ok:1"}))["success"] is True
    assert wired["order"] == ["release:a workload start", "deploy"]
    wired["order"].clear()
    wired["policy"].validate_image.side_effect = PolicyViolationError("image not allowed")
    result = await _run(wired["dispatcher"], "deploy_workload", {"image": "refused:1"})
    assert result["error_code"] == "policy_violation"
    assert wired["order"] == []


@pytest.mark.asyncio()
async def test_without_a_page_cache_guard_nothing_changes(tmp_path: Path) -> None:
    ray = MagicMock()
    ray.run_serve_app = AsyncMock(return_value={"deployed": True})
    dispatcher = CommandDispatcher(
        state_store=StateStore(tmp_path / "state.json"),
        runtime_manager=MagicMock(),
        policy_guard=MagicMock(),
        events=EventBuffer(),
        ray_manager=ray,
    )
    assert (await _run(dispatcher, "run_serve_app", {"app_name": "m"}))["result"] == {"deployed": True}


# -- the collector says whether the memory is unified ---------------------------------


@pytest.mark.asyncio()
@pytest.mark.parametrize(
    ("row", "unified"),
    [
        ("NVIDIA GB10, [N/A], [N/A], 0, 41", True),  # no memory of its own: nvidia-smi reports none
        ("NVIDIA RTX 4090, 24564, 1200, 3, 40", False),
    ],
)
async def test_the_nvidia_collector_reports_unified_memory(
    monkeypatch: pytest.MonkeyPatch, row: str, unified: bool,
) -> None:
    monkeypatch.setattr(nvidia, "find_tool", lambda name: name)
    monkeypatch.setattr(nvidia, "_run", AsyncMock(return_value=(0, row, "")))
    snapshot = await nvidia.NvidiaCollector().snapshot()
    assert snapshot.count == 1
    assert snapshot.unified_memory is unified
    assert "unified_memory" not in snapshot.to_dict()  # the inventory keeps its shape
