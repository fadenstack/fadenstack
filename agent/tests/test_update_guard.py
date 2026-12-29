"""No system update and no reboot while this machine serves model copies: the machine's own check.

The server refuses first (backend services/nodes/update_guard.py) and adds ``drain_checked`` once its
check passed. The agent checks again before ``apply_system_updates`` (Install, and Reboot Now): model
containers it started stop the update, since a drain does not move them, and so does a running Ray
runtime without ``drain_checked``.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from faden_agent import system_updater
from faden_agent.dispatcher import CommandDispatcher
from faden_agent.event_buffer import EventBuffer
from faden_agent.policy_guard import PolicyGuard
from faden_agent.ray.container import RayContainerRuntime
from faden_agent.runtime_manager import RuntimeManager
from faden_agent.runtimes import ContainerRuntimeError
from faden_agent.state_store import StateStore


def _dispatcher(
    tmp_path: Path, *, running: list[str] | Exception, ray_running: bool | Exception | None,
) -> CommandDispatcher:
    runtime = MagicMock()
    runtime.running_workloads = AsyncMock(side_effect=running) if isinstance(running, Exception) else AsyncMock(
        return_value=running,
    )
    ray = None
    if ray_running is not None:
        ray = MagicMock()
        ray.runtime_running = (
            AsyncMock(side_effect=ray_running) if isinstance(ray_running, Exception)
            else AsyncMock(return_value=ray_running)
        )
    return CommandDispatcher(
        state_store=StateStore(tmp_path / "state.json"),
        runtime_manager=runtime,
        policy_guard=PolicyGuard(),
        events=EventBuffer(),
        ray_manager=ray,
    )


@pytest.fixture()
def applied(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    async def apply_updates(_emit: Any, *, scope: str, update_config: dict[str, Any]) -> dict[str, Any]:
        calls.append({"scope": scope, **update_config})
        return {"scope": scope, "rebooting": False}

    monkeypatch.setattr(system_updater, "apply_updates", apply_updates)
    return calls


async def _apply(dispatcher: CommandDispatcher, payload: dict[str, Any]) -> dict[str, Any]:
    return await dispatcher.handle(
        {"id": "u-1", "command_type": "apply_system_updates", "payload": payload}, AsyncMock(),
    )


@pytest.mark.asyncio
async def test_model_containers_stop_it(tmp_path: Path, applied: list[dict[str, Any]]) -> None:
    result = await _apply(_dispatcher(tmp_path, running=["faden-rt-1"], ray_running=False),
                          {"scope": "all", "drain_checked": True})
    assert result["success"] is False
    assert result["error_code"] == "policy_violation"
    assert "faden-rt-1" in result["error_message"]
    assert applied == [], "nothing was installed"


@pytest.mark.asyncio
async def test_not_knowing_what_runs_stops_it(tmp_path: Path, applied: list[dict[str, Any]]) -> None:
    result = await _apply(_dispatcher(tmp_path, running=RuntimeError("docker is down"), ray_running=None),
                          {"scope": "all", "drain_checked": True})
    assert result["error_code"] == "policy_violation"
    assert "docker is down" in result["error_message"]
    assert applied == []


@pytest.mark.asyncio
async def test_ray_needs_the_servers_drain_check(tmp_path: Path, applied: list[dict[str, Any]]) -> None:
    refused = await _apply(_dispatcher(tmp_path, running=[], ray_running=True), {"scope": "system"})
    assert refused["error_code"] == "policy_violation"
    assert "Drain the machine first" in refused["error_message"]
    assert applied == []

    for drain_checked in ("true", 1, False):
        again = await _apply(_dispatcher(tmp_path / str(drain_checked), running=[], ray_running=True),
                             {"scope": "system", "drain_checked": drain_checked})
        assert again["error_code"] == "policy_violation", "only true itself counts"

    allowed = await _apply(_dispatcher(tmp_path / "ok", running=[], ray_running=True),
                           {"scope": "system", "reboot_policy": "if_required", "drain_checked": True})
    assert allowed["success"] is True
    assert applied == [{"scope": "system", "reboot_policy": "if_required"}]


@pytest.mark.asyncio
async def test_not_knowing_whether_ray_runs_stops_it(tmp_path: Path, applied: list[dict[str, Any]]) -> None:
    result = await _apply(_dispatcher(tmp_path, running=[], ray_running=RuntimeError("docker is down")),
                          {"scope": "all"})
    assert result["error_code"] == "policy_violation"
    assert "Could not check whether Ray runs" in result["error_message"]
    assert applied == []


def _ray_container(handler: Any) -> Any:
    container = MagicMock(spec=RayContainerRuntime)
    container._handler = MagicMock(return_value=handler)
    container._spec_for = MagicMock(return_value=None)
    return container


@pytest.mark.asyncio
async def test_the_ray_probe_raises_when_the_daemon_is_down_or_hangs() -> None:
    # inspect reads a down or hung daemon as "no such container"; ps fails on it.
    handler = MagicMock()
    handler.exists = AsyncMock(return_value=False)
    handler.ps = AsyncMock(side_effect=ContainerRuntimeError("docker ps -a timed out after 20s"))
    container = _ray_container(handler)
    with pytest.raises(ContainerRuntimeError, match="timed out"):
        await RayContainerRuntime.running_or_raise(container, "faden-ray-runtime")
    assert await RayContainerRuntime.is_running(container, "faden-ray-runtime") is False, "the lenient probe stays"


@pytest.mark.asyncio
@pytest.mark.parametrize(("lines", "running"), [
    (['{"Names": "faden-ray-runtime"}'], True),  # docker
    (['{"Names": ["other", "faden-ray-runtime"]}'], True),  # podman
    (['{"Names": "faden-ray-runtime-old"}', "not json"], False),
    ([], False),
])
async def test_the_ray_probe_reads_the_running_containers(lines: list[str], running: bool) -> None:
    handler = MagicMock()
    handler.ps = AsyncMock(return_value=lines)
    assert await RayContainerRuntime.running_or_raise(_ray_container(handler), "faden-ray-runtime") is running
    handler.ps.assert_awaited_once_with(all_=False)


@pytest.mark.asyncio
async def test_a_machine_without_the_container_program_runs_no_ray_container() -> None:
    handler = MagicMock()
    handler.ps = AsyncMock(side_effect=FileNotFoundError("docker"))
    assert await RayContainerRuntime.running_or_raise(_ray_container(handler), "faden-ray-runtime") is False


@pytest.mark.asyncio
async def test_a_machine_that_serves_nothing_updates(tmp_path: Path, applied: list[dict[str, Any]]) -> None:
    for ray_running in (None, False):
        result = await _apply(_dispatcher(tmp_path / str(ray_running), running=[], ray_running=ray_running),
                              {"scope": "all"})
        assert result["success"] is True
    assert len(applied) == 2


@pytest.mark.asyncio
async def test_check_system_updates_is_not_stopped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(system_updater, "check_updates", AsyncMock(return_value={"system": [], "firmware": []}))
    dispatcher = _dispatcher(tmp_path, running=["faden-rt-1"], ray_running=True)
    result = await dispatcher.handle({"id": "c-1", "command_type": "check_system_updates", "payload": {}}, AsyncMock())
    assert result["success"] is True


class _Docker:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.calls = 0

    async def ps(self, *, all_: bool = True, timeout_sec: float = 20) -> list[str]:
        assert all_ is False, "running containers only"
        self.calls += 1
        return [json.dumps(row) for row in self.rows] + ["not json"]


def _manager(tmp_path: Path, docker: _Docker, workloads: dict[str, dict[str, Any]]) -> RuntimeManager:
    store = StateStore(tmp_path / "state.json")
    store.state.workloads = workloads
    return RuntimeManager(runtime=docker, state_store=store, events=EventBuffer(), advertise_host="127.0.0.1")  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_running_workloads_are_the_recorded_containers_that_run(tmp_path: Path) -> None:
    docker = _Docker([{"Names": "faden-rt-1"}, {"Names": "faden-ray-runtime"}, {"Names": ["other", "faden-rt-3"]}])
    workloads = {
        "r1": {"container_name": "faden-rt-1"},
        "r2": {"container_name": "faden-rt-2"},  # stopped: its record stays until it is removed
        "r3": {"container_name": "faden-rt-3"},
    }
    assert await _manager(tmp_path, docker, workloads).running_workloads() == ["faden-rt-1", "faden-rt-3"]

    none = _Docker([{"Names": "faden-rt-1"}])
    assert await _manager(tmp_path / "none", none, {}).running_workloads() == []
    assert none.calls == 0, "no workload recorded: docker is not asked"
