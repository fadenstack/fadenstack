"""Serving on one Mac from the console: the one-call environment, and what a Mac refuses at deploy."""

from __future__ import annotations

from typing import Any

import pytest
from httpx import AsyncClient
from fastapi import FastAPI
import asyncio

from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from faden_backend.db.models.llm import LLMModel, ModelSource, ModelStatus
from faden_backend.services.inference.drivers.vllm_metal.environment_per_machine import (
    create_environment_per_machine,
)
from faden_backend.services.inference.service import ConflictError, DeploymentService
from tests.test_inference_api import API, authed_fapp, superuser  # noqa: F401  (fixtures)
from tests.test_native_bundles import MAC
from tests.test_standalone_driver import _environment, _member, _node, _spec

pytestmark = pytest.mark.anyio()


async def test_drivers_lists_ray_and_vllm_metal(authed_fapp: FastAPI, client: AsyncClient) -> None:
    response = await client.get(f"{API}/drivers")
    assert response.status_code == 200
    assert response.json() == ["ray", "vllm-metal"]


async def test_one_call_makes_the_environment_and_a_second_returns_it(dbsession: AsyncSession) -> None:
    mac = await _node(dbsession, MAC)
    env, created = await create_environment_per_machine(dbsession, mac.id)
    again, created_again = await create_environment_per_machine(dbsession, mac.id)
    assert created is True and created_again is False and again.id == env.id
    other = await _node(dbsession, MAC, host="10.0.0.10")
    second, _ = await create_environment_per_machine(dbsession, other.id)
    assert second.id != env.id and second.control_plane_id == env.control_plane_id  # one plane, one env per Mac


async def test_the_environment_is_never_named_after_the_mac_s_host_name(dbsession: AsyncSession) -> None:
    """A Mac that joined under its host name keeps it as its agent id; its environment does not take it."""
    named = await _node(dbsession, MAC)
    named.agent_id = "annas-macbook-pro"
    await dbsession.flush()
    env, _ = await create_environment_per_machine(dbsession, named.id)
    assert env.name == f"mac-{str(named.id)[:8]}"
    assert "anna" not in f"{env.name} {env.description}"

    # A Mac that joined under the agent's own default name (machine id) gives its environment that name.
    neutral = await _node(dbsession, MAC, host="10.0.0.11")
    neutral.agent_id = "mac-3f9a2c1b7d04"
    await dbsession.flush()
    env, _ = await create_environment_per_machine(dbsession, neutral.id)
    assert env.name == "mac-3f9a2c1b7d04"

    # The administrator's name wins.
    chosen = await _node(dbsession, MAC, host="10.0.0.12")
    env, _ = await create_environment_per_machine(dbsession, chosen.id, "studio")
    assert env.name == "studio"


async def test_a_mac_whose_agent_cannot_serve_gets_a_sentence(dbsession: AsyncSession) -> None:
    old = await _node(dbsession, {k: v for k, v in MAC.items() if k != "native_runtime"})
    with pytest.raises(ConflictError, match="native model runtime"):
        await create_environment_per_machine(dbsession, old.id)


async def test_a_mac_in_a_ray_cluster_is_refused(dbsession: AsyncSession) -> None:
    ray_env = await _environment(dbsession, driver="ray")
    mac = await _node(dbsession, MAC)
    await _member(dbsession, ray_env, mac)
    with pytest.raises(ConflictError, match="already a member"):
        await create_environment_per_machine(dbsession, mac.id)


async def test_the_endpoint_is_201_then_200(authed_fapp: FastAPI, client: AsyncClient, dbsession: AsyncSession) -> None:
    mac = await _node(dbsession, MAC)
    await dbsession.commit()
    url = f"{API}/environments/standalone"
    first = await client.post(url, json={"node_id": str(mac.id)})
    second = await client.post(url, json={"node_id": str(mac.id)})
    assert (first.status_code, second.status_code) == (201, 200), first.text
    assert first.json()["id"] == second.json()["id"]


async def test_mac_create_uses_the_vllm_metal_plane_and_reuses_the_environment(
    authed_fapp: FastAPI, client: AsyncClient, dbsession: AsyncSession,
) -> None:
    mac = await _node(dbsession, MAC)
    await dbsession.commit()
    url = f"{API}/environments/standalone"
    first = await client.post(url, json={"node_id": str(mac.id), "name": "mac-first"})
    assert first.status_code == 201, first.text
    env = first.json()

    plane = await client.get(f"{API}/control-planes/{env['control_plane_id']}")
    assert plane.status_code == 200, plane.text
    assert plane.json()["driver"] == "vllm-metal"
    assert plane.json()["name"] == "standalone"

    second = await client.post(url, json={"node_id": str(mac.id), "name": "mac-second"})
    assert second.status_code == 200, second.text
    assert second.json()["id"] == env["id"]


@pytest.mark.parametrize("lock", ["standalone-env:{node_id}", "standalone-plane"])
async def test_a_create_waits_for_the_one_before_it(
    authed_fapp: FastAPI, client: AsyncClient, dbsession: AsyncSession, _engine: AsyncEngine, lock: str,
) -> None:
    """Every backend process on one database queues on these two names: the machine's, then the shared plane's."""
    mac = await _node(dbsession, MAC)
    await dbsession.commit()
    async with _engine.connect() as earlier:
        await earlier.execute(
            text("SELECT pg_advisory_xact_lock(hashtext(:key))"), {"key": lock.format(node_id=mac.id)},
        )
        request = asyncio.create_task(client.post(f"{API}/environments/standalone", json={"node_id": str(mac.id)}))
        done, _ = await asyncio.wait({request}, timeout=1)
        await earlier.rollback()
        response = await request
    assert not done, "answered while the earlier request still held the lock"
    assert response.status_code == 201, response.text


async def _deployer(session: AsyncSession) -> tuple[Any, Any, Any]:
    env = await _environment(session)
    node = await _node(session, {**MAC, "metal": {"unified_memory_bytes": 64 * 2**30}})
    await _member(session, env, node)
    model = LLMModel(display_name="m", source=ModelSource.HUGGINGFACE, status=ModelStatus.AVAILABLE, hf_repo_id="o/m")
    session.add(model)
    await session.flush()
    service = DeploymentService(session)
    create = service.create

    async def guarded(**kw: Any) -> Any:
        return await create(allow_guarded=True, **kw)

    service.create = guarded  # type: ignore[method-assign]
    return env, model, service


@pytest.mark.parametrize(
    ("config", "words"),
    [
        ({"quantization": "gptq"}, "GPTQ"),
        ({"kv_cache_dtype": "fp8"}, "KV cache"),
        ({"enable_prefix_caching": True}, "prefix caching"),
        ({"gpu_memory_utilization": 0.95}, "at most about"),
    ],
)
async def test_a_mac_refuses_what_it_cannot_run(dbsession: AsyncSession, config: dict[str, Any], words: str) -> None:
    env, model, service = await _deployer(dbsession)
    with pytest.raises(ConflictError, match=words):
        await service.create(environment_id=env.id, model_id=model.id, name="a",
                             spec=_spec(engine={"name": "vllm", "config": config}))


async def test_a_mac_runs_one_model_at_a_time(dbsession: AsyncSession) -> None:
    env, model, service = await _deployer(dbsession)
    await service.create(environment_id=env.id, model_id=model.id, name="first", spec=_spec())
    with pytest.raises(ConflictError, match="one model at a time"):
        await service.create(environment_id=env.id, model_id=model.id, name="second", spec=_spec())


async def test_the_downgraded_agent_still_opens_its_environment(dbsession: AsyncSession) -> None:
    mac = await _node(dbsession, MAC)
    env, _ = await create_environment_per_machine(dbsession, mac.id)
    mac.capabilities_json = {k: v for k, v in MAC.items() if k != "native_runtime"}
    await dbsession.flush()
    again, created = await create_environment_per_machine(dbsession, mac.id, name="another")
    assert again.id == env.id and created is False


async def test_two_concurrent_requests_get_the_same_environment(_engine: AsyncEngine) -> None:
    """Real connections: the second request waits for the first and returns its environment."""
    from faden_backend.db.models.inference import (
        InferenceControlPlane,
        InferenceEnvironment,
        InferenceEnvironmentNode,
    )
    from faden_backend.db.models.node_control import InfraNode

    maker = async_sessionmaker(_engine, expire_on_commit=False)
    async with maker() as setup:
        node = InfraNode(agent_id="race-mac", host="10.9.9.9", status="healthy", capabilities_json=dict(MAC))
        setup.add(node)
        await setup.commit()
        node_id = node.id

    async def request(name: str) -> tuple[Any, bool]:
        async with maker() as session:
            result = await create_environment_per_machine(session, node_id, name)
            await session.commit()
            return result

    try:
        (a, made_a), (b, made_b) = await asyncio.gather(request("first"), request("second"))
        assert a.id == b.id
        assert sorted([made_a, made_b]) == [False, True]
        async with maker() as check:
            envs = (await check.execute(select(InferenceEnvironmentNode).where(InferenceEnvironmentNode.node_id == node_id))).scalars().all()
            assert len(envs) == 1
    finally:
        async with maker() as cleanup:
            member_envs = [m.environment_id for m in (await cleanup.execute(
                select(InferenceEnvironmentNode).where(InferenceEnvironmentNode.node_id == node_id))).scalars()]
            planes = [e.control_plane_id for e in (await cleanup.execute(
                select(InferenceEnvironment).where(InferenceEnvironment.id.in_(member_envs)))).scalars()]
            await cleanup.execute(delete(InferenceEnvironmentNode).where(InferenceEnvironmentNode.node_id == node_id))
            await cleanup.execute(delete(InferenceEnvironment).where(InferenceEnvironment.id.in_(member_envs)))
            await cleanup.execute(delete(InferenceControlPlane).where(InferenceControlPlane.id.in_(planes)))
            await cleanup.execute(delete(InfraNode).where(InfraNode.id == node_id))
            await cleanup.commit()
