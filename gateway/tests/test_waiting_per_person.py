"""At most a few of one person's requests wait for a model slot at the same time (ASVS 5.0 V2.4.1)."""

from __future__ import annotations

import asyncio
import time
import uuid

import pytest
from fastapi import FastAPI
from pydantic import ValidationError
from redis.asyncio import ConnectionPool
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from faden_gateway.db.models.gateway import LLMProviderInstance, ProviderType
from faden_gateway.services.cache.redis import RedisCache
from faden_gateway.services.gateway.errors import GatewayError
from faden_gateway.services.gateway.lease import LeaseManager, WaitingPeople
from faden_gateway.services.gateway.llm_adapter import LLMAdapter
from faden_gateway.services.gateway.routing import RouterService
from faden_gateway.settings import Settings, settings
from tests.test_gateway_pipeline_combined import ALIAS, _Observability, _seed, _token
from tests.test_slot_turns import _candidate, _Line, _size, _until
from tests.test_slot_wait_db_pool import _client, _model


def _router(pool: ConnectionPool, *, per_person: int = 4, wait: float = 5.0) -> RouterService:
    cache = RedisCache(pool)
    return RouterService(
        dao=None,  # type: ignore[arg-type]
        cache=cache,
        lease_manager=LeaseManager(cache, ttl_sec=30),
        capacity_wait_sec=wait,
        waiting_per_person=per_person,
    )


def test_four_may_wait_by_default_and_at_least_one() -> None:
    assert Settings.model_fields["capacity_wait_per_user"].default == 4
    with pytest.raises(ValidationError):
        Settings(capacity_wait_per_user=0)


@pytest.mark.anyio
async def test_a_persons_fifth_waiting_request_is_refused_at_once_and_another_person_still_waits(
    fake_redis_pool: ConnectionPool,
) -> None:
    line = _Line(fake_redis_pool, _router(fake_redis_pool), _candidate())
    await line.hold("first", person="p0")
    for name in ("a1", "a2", "a3", "a4"):
        await line.queue(name, person="burst")

    started = time.monotonic()
    with pytest.raises(GatewayError) as refused:
        await line.router.pick_and_lease(candidates=[line.model], request_id="a5", person="burst")
    assert time.monotonic() - started < 1, "refused at once, not after the wait"
    assert (refused.value.status_code, refused.value.code) == (429, "too_many_waiting")
    assert refused.value.error_type == "rate_limit_error"
    assert refused.value.headers["Retry-After"] == "5"
    assert await _size(fake_redis_pool, WaitingPeople.key("burst")) == 4
    assert await _size(fake_redis_pool, LeaseManager.queue_keys(line.model.instance_id)[0]) == 4

    await line.queue("b1", person="agent")
    holder = "first"
    for _ in range(2):
        holder = await line.free(holder)
    assert line.served == ["a1", "b1"]
    for task in line.tasks:
        task.cancel()
    await asyncio.gather(*line.tasks, return_exceptions=True)


@pytest.mark.anyio
async def test_one_request_id_sent_many_times_counts_each_time(fake_redis_pool: ConnectionPool) -> None:
    line = _Line(fake_redis_pool, _router(fake_redis_pool), _candidate())
    await line.hold("first", person="p0")
    for _ in range(4):
        line.tasks.append(asyncio.ensure_future(
            line.router.pick_and_lease(candidates=[line.model], request_id="same", person="burst"),
        ))

    async def four_wait() -> bool:
        return await _size(fake_redis_pool, WaitingPeople.key("burst")) == 4

    await _until(four_wait)
    with pytest.raises(GatewayError) as refused:
        await line.router.pick_and_lease(candidates=[line.model], request_id="same", person="burst")
    assert refused.value.code == "too_many_waiting"
    for task in line.tasks:
        task.cancel()
    await asyncio.gather(*line.tasks, return_exceptions=True)


@pytest.mark.anyio
async def test_requests_that_get_a_slot_at_once_do_not_count(fake_redis_pool: ConnectionPool) -> None:
    router = _router(fake_redis_pool, per_person=1)
    model = _candidate(slots=3)
    for n in range(3):
        await router.pick_and_lease(candidates=[model], request_id=f"r{n}", person="busy")
    assert await _size(fake_redis_pool, WaitingPeople.key("busy")) == 0
    waiting = asyncio.ensure_future(router.pick_and_lease(candidates=[model], request_id="w", person="busy"))

    async def queued() -> bool:
        return await _size(fake_redis_pool, LeaseManager.queue_keys(model.instance_id)[0]) == 1

    await _until(queued)
    waiting.cancel()
    await asyncio.gather(waiting, return_exceptions=True)


@pytest.mark.anyio
async def test_the_limit_counts_the_requests_of_every_gateway_worker(fake_redis_pool: ConnectionPool) -> None:
    workers = [_router(fake_redis_pool, per_person=2), _router(fake_redis_pool, per_person=2)]
    model = _candidate()
    await workers[0].pick_and_lease(candidates=[model], request_id="holder", person="p0")
    waiting = [
        asyncio.ensure_future(worker.pick_and_lease(candidates=[model], request_id=f"w{n}", person="busy"))
        for n, worker in enumerate(workers)
    ]

    async def both_wait() -> bool:
        return await _size(fake_redis_pool, WaitingPeople.key("busy")) == 2

    await _until(both_wait)
    for worker in workers:
        with pytest.raises(GatewayError) as refused:
            await worker.pick_and_lease(candidates=[model], request_id=f"more-{uuid.uuid4()}", person="busy")
        assert refused.value.code == "too_many_waiting"
    for task in waiting:
        task.cancel()
    await asyncio.gather(*waiting, return_exceptions=True)


@pytest.mark.anyio
async def test_the_gateway_answers_429_with_retry_after_when_too_many_wait(
    fastapi_app: FastAPI, db_session: AsyncSession, fake_redis_pool: ConnectionPool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    instance_id = await _seed(db_session, provider=ProviderType.VLLM, pii=None)
    await db_session.execute(
        update(LLMProviderInstance).where(LLMProviderInstance.id == instance_id).values(max_concurrency=1),
    )
    fastapi_app.state.gateway_observability = _Observability()
    monkeypatch.setattr(settings, "capacity_wait_per_user", 1)
    monkeypatch.setattr(settings, "capacity_wait_sec", 10.0)
    monkeypatch.setattr(LLMAdapter, "completion", _model)
    lease = LeaseManager(fastapi_app.state.cache_backend, ttl_sec=90)
    assert await lease.take_turn(candidates=[(instance_id, 1)], request_id="holder", round_=None) == 0

    def send(c: object) -> asyncio.Future[object]:
        return asyncio.ensure_future(c.post(  # type: ignore[attr-defined]
            "/v1/chat/completions", headers={"Authorization": f"Bearer {_token()}"},
            json={"model": ALIAS, "messages": [{"role": "user", "content": "hi"}]},
        ))

    async with _client(fastapi_app, timeout=15.0) as c:
        first = send(c)

        async def queued() -> bool:
            return await _size(fake_redis_pool, LeaseManager.queue_keys(instance_id)[0]) == 1

        await _until(queued)
        second = await send(c)
        await lease.release(instance_id=instance_id, request_id="holder")
        answered = await first
    assert second.status_code == 429, second.text  # type: ignore[attr-defined]
    assert second.headers["Retry-After"] == "5"  # type: ignore[attr-defined]
    error = second.json()["error"]  # type: ignore[attr-defined]
    assert (error["type"], error["code"]) == ("rate_limit_error", "too_many_waiting")
    assert answered.status_code == 200, answered.text  # type: ignore[attr-defined]
