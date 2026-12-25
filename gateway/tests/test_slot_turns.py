"""Requests that wait for a model slot take it in turn, each person's first before anyone's second."""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from fastapi import FastAPI
from redis.asyncio import ConnectionPool, Redis
from sqlalchemy.ext.asyncio import AsyncSession

from faden_gateway.db.dao.gateway_dao import RoutedInstance
from faden_gateway.db.models.gateway import ProviderType
from faden_gateway.services.cache.redis import RedisCache
from faden_gateway.services.gateway.errors import GatewayError
from faden_gateway.services.gateway.lease import LeaseManager, WaitingPeople, person_of
from faden_gateway.services.gateway.llm_adapter import LLMAdapter
from faden_gateway.services.gateway.routing import RouterService, RoutingDecision
from faden_gateway.settings import Settings
from tests.test_gateway_pipeline_combined import ALIAS, _Observability, _seed, _token
from tests.test_slot_wait_db_pool import _client, _model


def _candidate(slots: int = 1, weight: float = 1.0) -> RoutedInstance:
    return RoutedInstance(
        alias="m",
        instance_id=uuid.uuid4(),
        provider_type=ProviderType.VLLM,
        base_url="http://192.0.2.10:8000",
        weight=weight,
        max_concurrency=slots,
        source_kind="inference_deployment",
    )


def _router(pool: ConnectionPool, wait: float = 5.0) -> RouterService:
    cache = RedisCache(pool)
    lease = LeaseManager(cache, ttl_sec=30)
    return RouterService(
        dao=None, cache=cache, lease_manager=lease, capacity_wait_sec=wait,  # type: ignore[arg-type]
    )


async def _until(check: Callable[[], Awaitable[bool]], timeout: float = 3.0) -> None:
    deadline = time.monotonic() + timeout
    while not await check():
        assert time.monotonic() < deadline, "the state did not come"
        await asyncio.sleep(0.01)


async def _size(pool: ConnectionPool, key: str) -> int:
    async with Redis(connection_pool=pool) as redis:
        return int(await redis.zcard(key))


class _Line:
    """Requests sent to one model with one slot; who got the slot, in order."""

    def __init__(self, pool: ConnectionPool, router: RouterService, model: RoutedInstance) -> None:
        self.pool, self.router, self.model = pool, router, model
        self.served: list[str] = []
        self.held: dict[str, RoutingDecision] = {}
        self.tasks: list[asyncio.Task[Any]] = []

    async def hold(self, name: str, person: str) -> None:
        self.held[name] = await self._take(name, person)

    async def _take(self, name: str, person: str) -> RoutingDecision:
        return await self.router.pick_and_lease(candidates=[self.model], request_id=name, person=person)

    async def queue(self, name: str, person: str) -> None:
        """Send *name* and wait until it is in the queue, so that the next one comes after it."""
        before = await _size(self.pool, LeaseManager.queue_keys(self.model.instance_id)[0])

        async def go() -> None:
            self.held[name] = await self._take(name, person)
            self.served.append(name)

        self.tasks.append(asyncio.ensure_future(go()))

        async def queued() -> bool:
            return await _size(self.pool, LeaseManager.queue_keys(self.model.instance_id)[0]) > before

        await _until(queued)

    async def free(self, name: str) -> str:
        """*name* gives its slot back; who took it."""
        served = len(self.served)
        await self.router.release(self.held.pop(name))

        async def taken() -> bool:
            return len(self.served) > served

        await _until(taken)
        return self.served[-1]


@pytest.mark.anyio
async def test_waiting_requests_take_a_freed_slot_in_the_order_they_came(
    fake_redis_pool: ConnectionPool,
) -> None:
    line = _Line(fake_redis_pool, _router(fake_redis_pool), _candidate())
    await line.hold("first", person="p0")
    for name in ("b", "c", "d"):
        await line.queue(name, person=f"person-{name}")

    holder = "first"
    for _ in range(3):
        holder = await line.free(holder)
    assert line.served == ["b", "c", "d"]


@pytest.mark.anyio
async def test_a_persons_second_waiting_request_comes_after_anothers_first(
    fake_redis_pool: ConnectionPool,
) -> None:
    # One person sends three at once; another, one after the other as an agent does, sends one later.
    line = _Line(fake_redis_pool, _router(fake_redis_pool), _candidate())
    await line.hold("first", person="p0")
    for name in ("a1", "a2", "a3"):
        await line.queue(name, person="burst")
    await line.queue("b1", person="agent")

    holder = "first"
    for _ in range(4):
        holder = await line.free(holder)
    assert line.served == ["a1", "b1", "a2", "a3"]


@pytest.mark.anyio
async def test_a_newcomer_does_not_take_a_slot_someone_waits_for(fake_redis_pool: ConnectionPool) -> None:
    lease = LeaseManager(RedisCache(fake_redis_pool), ttl_sec=30)
    model = (uuid.uuid4(), 1)
    assert await lease.take_turn(candidates=[model], request_id="holder", round_=None) == 0
    assert await lease.take_turn(candidates=[model], request_id="waiter", round_=0) is None
    await lease.release(instance_id=model[0], request_id="holder")

    assert await lease.take_turn(candidates=[model], request_id="newcomer", round_=None) is None
    assert await lease.take_turn(candidates=[model], request_id="waiter", round_=0) == 0
    assert await _size(fake_redis_pool, LeaseManager.queue_keys(model[0])[0]) == 0, "it left the queue"


@pytest.mark.anyio
async def test_a_waiter_that_stopped_asking_leaves_the_queue(fake_redis_pool: ConnectionPool) -> None:
    # Its worker went away: nothing asks for it any more, and it holds up nobody for long.
    lease = LeaseManager(RedisCache(fake_redis_pool), ttl_sec=30)
    model = (uuid.uuid4(), 1)
    assert await lease.take_turn(candidates=[model], request_id="holder", round_=None) == 0
    assert await lease.take_turn(candidates=[model], request_id="gone", round_=0) is None
    await lease.release(instance_id=model[0], request_id="holder")

    assert await lease.take_turn(candidates=[model], request_id="next", round_=None, stale_sec=0.3) is None
    await asyncio.sleep(0.4)
    assert await lease.take_turn(candidates=[model], request_id="next", round_=None, stale_sec=0.3) == 0


@pytest.mark.anyio
@pytest.mark.parametrize("how", ["timed_out", "cancelled"])
async def test_a_request_that_stops_waiting_leaves_the_queue(
    fake_redis_pool: ConnectionPool, how: str,
) -> None:
    router = _router(fake_redis_pool, wait=0.4 if how == "timed_out" else 5.0)
    model = _candidate()
    await router.pick_and_lease(candidates=[model], request_id="holder", person="p0")
    waiting = asyncio.ensure_future(router.pick_and_lease(candidates=[model], request_id="w", person="p1"))
    if how == "timed_out":
        with pytest.raises(GatewayError) as refused:
            await waiting
        assert refused.value.status_code == 503
        assert refused.value.headers["Retry-After"] == "5", "it says when to try again"
    else:
        async def queued() -> bool:
            return await _size(fake_redis_pool, LeaseManager.queue_keys(model.instance_id)[0]) == 1

        await _until(queued)
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
    for key in (*LeaseManager.queue_keys(model.instance_id), WaitingPeople.key("p1")):
        assert await _size(fake_redis_pool, key) == 0, key


@pytest.mark.anyio
async def test_without_a_wait_the_refusal_comes_at_once_and_says_when_to_try_again(
    fake_redis_pool: ConnectionPool,
) -> None:
    router = _router(fake_redis_pool, wait=0)
    model = _candidate()
    await router.pick_and_lease(candidates=[model], request_id="holder", person="p0")
    with pytest.raises(GatewayError) as refused:
        await router.pick_and_lease(candidates=[model], request_id="w", person="p1")
    assert (refused.value.status_code, refused.value.code) == (503, "no_capacity")
    assert refused.value.headers["Retry-After"] == "5"
    assert await _size(fake_redis_pool, LeaseManager.queue_keys(model.instance_id)[0]) == 0


@pytest.mark.anyio
async def test_a_free_slot_goes_to_the_least_loaded_copy_then_the_heavier_one(
    fake_redis_pool: ConnectionPool,
) -> None:
    router = _router(fake_redis_pool)
    busy, idle = _candidate(slots=2), _candidate(slots=2)
    await router.pick_and_lease(candidates=[busy], request_id="earlier", person="p0")
    chosen = await router.pick_and_lease(candidates=[busy, idle], request_id="r1", person="p1")
    assert chosen.candidate is idle

    light, heavy = _candidate(slots=4, weight=1.0), _candidate(slots=4, weight=5.0)
    chosen = await router.pick_and_lease(candidates=[light, heavy], request_id="r2", person="p1")
    assert chosen.candidate is heavy


@pytest.mark.anyio
async def test_a_chat_waits_in_the_turn_of_the_person_who_sent_it(
    fastapi_app: FastAPI, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _seed(db_session, provider=ProviderType.VLLM, pii=None)
    fastapi_app.state.gateway_observability = _Observability()
    people: list[str | None] = []
    lease = RouterService.pick_and_lease

    async def slot(self: RouterService, **kw: Any) -> Any:
        people.append(kw.get("person"))
        return await lease(self, **kw)

    monkeypatch.setattr(RouterService, "pick_and_lease", slot)
    monkeypatch.setattr(LLMAdapter, "completion", _model)
    async with _client(fastapi_app) as c:
        r = await c.post("/v1/chat/completions", headers={"Authorization": f"Bearer {_token()}"}, json={
            "model": ALIAS, "messages": [{"role": "user", "content": "hi"}],
        })
    assert r.status_code == 200, r.text
    assert people == [person_of("tenant-a", "user-1")]


@pytest.mark.anyio
async def test_a_persons_next_request_goes_before_anothers_later_one(fake_redis_pool: ConnectionPool) -> None:
    # Once a person's oldest waiting request has its slot, their next one is first in line among those
    # that come later: it does not wait behind every later request of someone who sends one at a time.
    line = _Line(fake_redis_pool, _router(fake_redis_pool), _candidate())
    await line.hold("first", person="p0")
    await line.queue("a1", person="burst")
    await line.queue("a2", person="burst")
    await line.queue("b1", person="agent")

    holder = await line.free("first")
    holder = await line.free(holder)
    assert line.served == ["a1", "b1"]
    await asyncio.sleep(0.4)  # a2 asks again, now the burst's oldest waiting request
    await line.queue("b2", person="agent")
    holder = await line.free(holder)
    holder = await line.free(holder)
    assert line.served == ["a1", "b1", "a2", "b2"]


@pytest.mark.anyio
async def test_a_clients_request_id_stands_for_one_request_only(fake_redis_pool: ConnectionPool) -> None:
    # A client chooses its own request id (x-request-id); two requests with the same id hold two slots.
    router = _router(fake_redis_pool, wait=0.4)
    model = _candidate(slots=1)
    first = await router.pick_and_lease(candidates=[model], request_id="same", person="p1")
    with pytest.raises(GatewayError) as refused:
        await router.pick_and_lease(candidates=[model], request_id="same", person="p2")
    assert refused.value.code == "no_capacity"
    assert first.lease_id != "same"
    assert await router.lease_manager.in_flight(model.instance_id) == 1
    await router.release(first)
    assert await router.lease_manager.in_flight(model.instance_id) == 0


@pytest.mark.anyio
async def test_a_slot_taken_as_the_request_stops_is_given_back(
    fake_redis_pool: ConnectionPool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Cancelled while the script's answer was on its way: the slot was taken, the request never knew.
    router = _router(fake_redis_pool)
    model = _candidate(slots=1)
    take = LeaseManager.take_turn

    async def taken_then_cancelled(self: LeaseManager, **kw: Any) -> int | None:
        await take(self, **kw)
        raise asyncio.CancelledError

    monkeypatch.setattr(LeaseManager, "take_turn", taken_then_cancelled)
    with pytest.raises(asyncio.CancelledError):
        await router.pick_and_lease(candidates=[model], request_id="r", person="p1")
    assert await router.lease_manager.in_flight(model.instance_id) == 0


@pytest.mark.anyio
async def test_a_request_leaves_the_persons_set_even_when_leaving_the_queue_fails(
    fake_redis_pool: ConnectionPool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    router = _router(fake_redis_pool, wait=0.3)
    model = _candidate(slots=1)
    await router.pick_and_lease(candidates=[model], request_id="holder", person="p0")

    async def broken(self: LeaseManager, *_: Any) -> None:
        raise ConnectionError

    monkeypatch.setattr(LeaseManager, "leave_turn", broken)
    with pytest.raises(ConnectionError):
        await router.pick_and_lease(candidates=[model], request_id="w", person="p1")
    assert await _size(fake_redis_pool, WaitingPeople.key("p1")) == 0


@pytest.mark.anyio
async def test_a_second_cancel_does_not_stop_the_clean_up(
    fake_redis_pool: ConnectionPool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    router = _router(fake_redis_pool)
    model = _candidate(slots=1)
    await router.pick_and_lease(candidates=[model], request_id="holder", person="p0")
    leave, cleaning = LeaseManager.leave_turn, asyncio.Event()

    async def slow_leave(self: LeaseManager, *args: Any) -> None:
        cleaning.set()
        await asyncio.sleep(0.2)
        await leave(self, *args)

    monkeypatch.setattr(LeaseManager, "leave_turn", slow_leave)
    waiting = asyncio.ensure_future(router.pick_and_lease(candidates=[model], request_id="w", person="p1"))

    async def queued() -> bool:
        return await _size(fake_redis_pool, LeaseManager.queue_keys(model.instance_id)[0]) == 1

    await _until(queued)
    waiting.cancel()
    await cleaning.wait()
    waiting.cancel()
    await asyncio.gather(waiting, return_exceptions=True)

    async def left() -> bool:
        sizes = [await _size(fake_redis_pool, k) for k in (
            *LeaseManager.queue_keys(model.instance_id), WaitingPeople.key("p1"),
        )]
        return sizes == [0, 0, 0]

    await _until(left)


def test_a_request_waits_up_to_15_seconds_for_a_slot_by_default() -> None:
    assert Settings.model_fields["capacity_wait_sec"].default == 15.0


def test_a_person_is_known_to_the_cache_by_a_digest_only() -> None:
    user = str(uuid.uuid4())
    name = person_of("tenant-a", user)
    assert user not in name
    assert name != person_of("tenant-b", user)
    assert name == person_of("tenant-a", user)
