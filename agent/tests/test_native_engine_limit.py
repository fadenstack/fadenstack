"""One engine per Mac in this build: the limit comes from the build, not from the configuration."""

from __future__ import annotations

import asyncio
import sys

import pytest

from faden_agent.config import AgentConfig
from faden_agent.native import NativeError, manager as manager_module
from tests.test_native_worker_folders import Setup, setup  # noqa: F401 - the fixture

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX native worker")


# ── one engine in this build ──────────────────────────────────────


def test_the_limit_is_a_constant_of_the_build() -> None:
    assert manager_module.PREVIEW_MAX_ENGINES == 1


@pytest.mark.asyncio
async def test_the_environment_cannot_raise_the_limit(
    setup: Setup, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    monkeypatch.setenv("FADEN_NODE_AGENT_NATIVE_MAX_WORKERS", "2")
    config = AgentConfig.from_env()
    assert config.native_max_workers == 2  # the file and the environment can say it...
    manager = setup.manager(max_workers=config.native_max_workers)
    first = setup.deployment()
    await manager.start_native_worker(setup.payload(first))
    with pytest.raises(NativeError) as refused:
        await manager.start_native_worker(setup.payload(setup.deployment()))
    assert refused.value.error_code == "worker_exists" and "at most 1 native worker" in str(refused.value)
    assert (await manager.native_runtime_status())["max_workers"] == 1  # ...the build says one


@pytest.mark.asyncio
async def test_two_starts_at_once_let_exactly_one_proceed(setup: Setup) -> None:  # noqa: F811
    manager = setup.manager(max_workers=2)
    ids = [setup.deployment(), setup.deployment()]
    results = await asyncio.gather(
        *(manager.start_native_worker(setup.payload(d)) for d in ids), return_exceptions=True,
    )
    started = [r for r in results if isinstance(r, dict)]
    refused = [r for r in results if isinstance(r, NativeError)]
    assert len(started) == 1 and len(refused) == 1, results
    assert refused[0].error_code == "worker_exists"
    live = [r for r in manager._records() if r["state"] in manager_module.LIVE]  # noqa: SLF001
    assert len(live) == 1


@pytest.mark.asyncio
async def test_after_an_agent_restart_that_adopts_an_engine_a_new_start_is_refused(setup: Setup) -> None:  # noqa: F811
    first, running = setup.manager(max_workers=2), setup.deployment()
    await setup.run(first, running)
    await first.close()  # the agent goes; the engine stays
    second = setup.manager(max_workers=2)
    assert (await second.reconcile())["adopted"] == [running]
    with pytest.raises(NativeError) as refused:
        await second.start_native_worker(setup.payload(setup.deployment()))
    assert refused.value.error_code == "worker_exists" and running in str(refused.value)
    await second.stop_native_worker({"deployment_id": running, "grace_s": 0.5})


@pytest.mark.asyncio
async def test_a_new_generation_of_the_running_engine_is_not_a_second_engine(setup: Setup) -> None:  # noqa: F811
    manager, deployment_id = setup.manager(), setup.deployment()
    await setup.run(manager, deployment_id)
    again = await manager.start_native_worker({**setup.payload(deployment_id), "generation": 2})
    assert again["ok"] is True
    await manager.stop_native_worker({"deployment_id": deployment_id, "grace_s": 0.5})
