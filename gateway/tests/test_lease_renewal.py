"""A request keeps its model slot for as long as it runs, not only for the lease's time (lease.py).

The slot's score was the request's start, and every acquire dropped scores older than the lease (90 s). A whole
answer of 30 minutes stopped counting after 90 s, and the model took more requests than its max_concurrency.
Each worker now renews the slots it holds. A slot runs out when its worker stops renewing it: the worker died,
or nothing that could release the slot is left. The lease here is 1 s, so "longer than the lease" is seconds.
"""

from __future__ import annotations

import asyncio
import gc
import logging
import time
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from pydantic import ValidationError
from redis.asyncio import ConnectionPool, Redis
from sqlalchemy.ext.asyncio import AsyncSession

from faden_gateway.services.cache.redis import RedisCache
from faden_gateway.services.gateway import governance as gov
from faden_gateway.services.gateway import lease
from faden_gateway.services.gateway.lease import LeaseManager, renew_loop
from faden_gateway.services.gateway.llm_adapter import LLMAdapter
from faden_gateway.services.gateway.routing import RouterService, RoutingDecision
from faden_gateway.services.gateway.service import GatewayService
from faden_gateway.settings import Settings, settings
from tests.test_gateway_knowledge_tools import _call, _Knowledge, _Model, _say
from tests.test_gateway_pipeline_combined import ALIAS
from tests.test_governance import EVENTS, _faden, _headers, _rule, _setup

TTL = 1
MODEL = "instance-a"
#: What this process holds, and the script that renews it (lease.py).
HELD = lease._HELD  # noqa: SLF001
RENEW_LUA = lease._RENEW_LUA  # noqa: SLF001


class _Holder:
    """Stands for a request's routing decision: what holds its slot."""


class _Streaming:
    """A stream's routing decision: it says since when its client has taken nothing."""

    def __init__(self) -> None:
        self.client_wait = lease.ClientWait()


@pytest.fixture(autouse=True)
def _no_slots_held() -> Any:
    HELD.clear()
    lease._HOLDS.clear()  # noqa: SLF001
    yield
    HELD.clear()
    lease._HOLDS.clear()  # noqa: SLF001


@pytest.fixture
def manager(fake_redis_pool: ConnectionPool) -> LeaseManager:
    return LeaseManager(RedisCache(fake_redis_pool), ttl_sec=TTL)


async def _take(manager: LeaseManager, request_id: str, holder: object | None) -> bool:
    return await manager.try_acquire(instance_id=MODEL, request_id=request_id, max_concurrency=1, holder=holder)


async def _run_for(seconds: float, manager: LeaseManager, *, renewing: bool) -> None:
    """Let *seconds* pass, renewing every 0.3 s as the loop would, or not at all."""
    for _ in range(round(seconds / 0.3)):
        await asyncio.sleep(0.3)
        if renewing:
            await manager.renew()


@pytest.mark.anyio
async def test_a_request_that_runs_longer_than_the_lease_keeps_its_slot(manager: LeaseManager) -> None:
    holder = _Holder()
    assert await _take(manager, "long-answer", holder)
    await _run_for(2.4, manager, renewing=True)  # more than twice the lease
    assert await manager.in_flight(MODEL) == 1
    assert not await _take(manager, "another", _Holder()), "the model is full while the long answer runs"
    await manager.release(instance_id=MODEL, request_id="long-answer")
    assert await _take(manager, "another", _Holder())


@pytest.mark.anyio
async def test_a_worker_that_stops_renewing_frees_the_slot_within_the_lease(manager: LeaseManager) -> None:
    """A worker that died renews nothing: its slots run out after the lease, as every slot did before."""
    holder = _Holder()
    assert await _take(manager, "on-a-dead-worker", holder)
    await _run_for(1.5, manager, renewing=False)
    assert await manager.in_flight(MODEL) == 0
    assert await _take(manager, "another", _Holder())


@pytest.mark.anyio
async def test_a_slot_nothing_can_release_is_no_longer_renewed(manager: LeaseManager) -> None:
    """A stream that never started holds a slot no finally block will give back: it runs out by itself."""
    holder: object | None = _Holder()
    assert await _take(manager, "never-started", holder)
    del holder
    gc.collect()
    await _run_for(1.5, manager, renewing=True)
    assert await manager.in_flight(MODEL) == 0
    assert HELD == {}


@pytest.mark.anyio
async def test_a_slot_whose_client_takes_nothing_is_left_to_run_out(manager: LeaseManager) -> None:
    """A stream read a byte now and then held its slot for good, while the model was long done (ASVS 5.0 V2.4.1)."""
    stalled, reading = _Streaming(), _Streaming()
    assert await manager.try_acquire(instance_id=MODEL, request_id="stalled", max_concurrency=2, holder=stalled)
    assert await manager.try_acquire(instance_id=MODEL, request_id="reading", max_concurrency=2, holder=reading)
    stalled.client_wait.since = time.monotonic()
    for _ in range(5):
        await asyncio.sleep(0.3)
        await manager.renew(stalled_after_sec=0.2)
    assert await manager.in_flight(MODEL) == 1, "the stream that reads keeps its slot; the other's ran out"


@pytest.mark.anyio
async def test_a_client_that_takes_the_answer_again_in_time_keeps_its_slot(manager: LeaseManager) -> None:
    slow = _Streaming()
    assert await _take(manager, "slow", slow)
    slow.client_wait.since = time.monotonic()
    await asyncio.sleep(0.5)
    await manager.renew(stalled_after_sec=0.2)  # not renewed: it has waited longer than that
    slow.client_wait.since = None  # its client took the piece
    for _ in range(4):
        await asyncio.sleep(0.3)
        await manager.renew(stalled_after_sec=0.2)
    assert await manager.in_flight(MODEL) == 1


@pytest.mark.anyio
async def test_a_released_slot_is_neither_renewed_nor_reported_lost(
    manager: LeaseManager, caplog: pytest.LogCaptureFixture,
) -> None:
    holder = _Holder()
    assert await _take(manager, "short", holder)
    await manager.release(instance_id=MODEL, request_id="short")
    with caplog.at_level(logging.WARNING, logger=lease.__name__):
        assert await manager.renew() == 0
    assert await manager.in_flight(MODEL) == 0
    assert not caplog.records


@pytest.mark.anyio
async def test_a_slot_redis_lost_is_said_once_and_not_taken_back(
    manager: LeaseManager, fake_redis_pool: ConnectionPool, caplog: pytest.LogCaptureFixture,
) -> None:
    holder = _Holder()
    assert await _take(manager, "running", holder)
    async with Redis(connection_pool=fake_redis_pool) as redis:
        await redis.delete(LeaseManager.active_key(MODEL))
    with caplog.at_level(logging.WARNING, logger=lease.__name__):
        assert await manager.renew() == 1
        assert await manager.renew() == 0
    assert len(caplog.records) == 1 and "lost their model slot" in caplog.records[0].getMessage()
    assert await manager.in_flight(MODEL) == 0


@pytest.mark.anyio
async def test_a_release_during_a_renewal_is_not_taken_for_a_lost_slot(
    manager: LeaseManager, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    holder = _Holder()
    assert await _take(manager, "ending", holder)
    real = manager.cache.eval_lua

    async def released_meanwhile(script: str, num_keys: int, *args: str) -> str:
        if script == RENEW_LUA:
            await manager.release(instance_id=MODEL, request_id="ending")
        return await real(script, num_keys, *args)

    monkeypatch.setattr(manager.cache, "eval_lua", released_meanwhile)
    with caplog.at_level(logging.WARNING, logger=lease.__name__):
        assert await manager.renew() == 0
    assert not caplog.records
    assert await manager.in_flight(MODEL) == 0


@pytest.mark.anyio
async def test_one_script_renews_all_of_an_instances_slots(
    manager: LeaseManager, monkeypatch: pytest.MonkeyPatch,
) -> None:
    holders = [_Holder() for _ in range(3)]
    for i, holder in enumerate(holders):
        assert await manager.try_acquire(instance_id=MODEL, request_id=f"a{i}", max_concurrency=5, holder=holder)
    other = _Holder()
    assert await manager.try_acquire(instance_id="instance-b", request_id="b0", max_concurrency=5, holder=other)
    calls: list[tuple[str, ...]] = []
    real = manager.cache.eval_lua

    async def counted(script: str, num_keys: int, *args: str) -> str:
        if script == RENEW_LUA:
            calls.append(args)
        return await real(script, num_keys, *args)

    monkeypatch.setattr(manager.cache, "eval_lua", counted)
    await manager.renew()
    assert sorted((args[0], len(args) - 2) for args in calls) == [
        (LeaseManager.active_key(MODEL), 3), (LeaseManager.active_key("instance-b"), 1),
    ]


@pytest.mark.anyio
async def test_a_lease_without_a_holder_runs_out_as_before(manager: LeaseManager) -> None:
    assert await _take(manager, "unheld", None)
    assert HELD == {}
    await _run_for(1.5, manager, renewing=True)
    assert await manager.in_flight(MODEL) == 0


@pytest.mark.anyio
async def test_the_loop_renews_until_it_is_cancelled(manager: LeaseManager) -> None:
    holder = _Holder()
    assert await _take(manager, "streaming", holder)
    loop = asyncio.create_task(renew_loop(manager.cache, ttl_sec=TTL, every_sec=0.2))
    try:
        await asyncio.sleep(2.0)
        assert await manager.in_flight(MODEL) == 1
    finally:
        loop.cancel()
    await asyncio.sleep(1.3)
    assert await manager.in_flight(MODEL) == 0


@pytest.mark.anyio
async def test_the_router_holds_each_slot_by_its_decision(manager: LeaseManager) -> None:
    """The decision a request keeps until it releases its slot is what keeps the slot renewed."""

    class _Candidate:
        instance_id = MODEL
        max_concurrency = 1
        weight = 1.0

    router = RouterService(dao=None, cache=manager.cache, lease_manager=manager, capacity_wait_sec=0)  # type: ignore[arg-type]
    decision = await router.pick_and_lease(candidates=[_Candidate()], request_id="routed")  # type: ignore[list-item]
    assert isinstance(decision, RoutingDecision)
    # Under its own id, not the request's: requests may share one (test_gateway_mixed_models).
    assert decision.lease_id != "routed"
    assert HELD[(LeaseManager.active_key(MODEL), decision.lease_id)]() is decision
    await router.release(decision)
    assert HELD == {}


# ── A person deciding on an approval ────────────────────────────────


async def _slots_taken(pool: ConnectionPool) -> int:
    async with Redis(connection_pool=pool) as redis:
        return sum([await redis.zcard(key) async for key in redis.scan_iter("llm:inflight:*")])


@pytest.mark.anyio
@pytest.mark.parametrize("approved", [True, False], ids=["approved", "declined"])
async def test_a_slot_goes_to_others_while_a_person_decides(
    *, approved: bool, fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession,
    fake_redis_pool: ConnectionPool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An approval may wait minutes; the model is not in use meanwhile. Each round runs with its slot."""
    await _setup(fastapi_app, db_session)
    await _rule(db_session, "knowledge_search", "approval_required", "Searching needs your OK.")
    _Knowledge(monkeypatch)
    _Model(monkeypatch, _call("knowledge_search", {"query": "launch"}), _say("Done."))
    answer = LLMAdapter.completion
    on_the_model: list[int] = []

    async def counted(self: LLMAdapter, **kwargs: Any) -> Any:
        on_the_model.append(await _slots_taken(fake_redis_pool))
        return await answer(self, **kwargs)

    monkeypatch.setattr(LLMAdapter, "completion", counted)
    while_asked: list[int] = []

    async def person() -> None:
        while not gov.approvals.waiting():
            await asyncio.sleep(0.01)
        while_asked.append(await _slots_taken(fake_redis_pool))
        (approval_id,) = gov.approvals.waiting()
        r = await client.post(f"/v1/approvals/{approval_id}", headers=_headers(), json={"approved": approved})
        assert r.status_code == 200, r.text

    r, _ = await asyncio.gather(client.post("/v1/chat/completions", headers=_headers(**EVENTS), json={
        "model": ALIAS, "stream": True, "messages": [{"role": "user", "content": "When is the launch?"}],
    }), asyncio.wait_for(person(), 10))
    assert r.status_code == 200, r.text
    assert any(e.get("name") == "faden.approval_required" for e in _faden(r.text))
    assert on_the_model == [1, 1], "each round on the model holds its slot"
    assert while_asked == [0], "nobody's slot while the person decides"
    assert await _slots_taken(fake_redis_pool) == 0
    assert HELD == {}


@pytest.mark.anyio
async def test_a_full_model_after_the_answer_is_waited_for(
    *, fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession,
    fake_redis_pool: ConnectionPool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Someone took the slot meanwhile: the next round waits for it, as a new request would, then runs."""
    await _setup(fastapi_app, db_session)
    await _rule(db_session, "knowledge_search", "approval_required", "Searching needs your OK.")
    _Knowledge(monkeypatch)
    _Model(monkeypatch, _call("knowledge_search", {"query": "launch"}), _say("Done."))
    answer = LLMAdapter.completion
    on_the_model: list[int] = []

    keys: list[str] = []

    async def counted(self: LLMAdapter, **kwargs: Any) -> Any:
        on_the_model.append(await _slots_taken(fake_redis_pool))
        async with Redis(connection_pool=fake_redis_pool) as redis:
            keys.extend(key for key in [k.decode() async for k in redis.scan_iter("llm:inflight:*")] if key not in keys)
        return await answer(self, **kwargs)

    monkeypatch.setattr(LLMAdapter, "completion", counted)
    manager = LeaseManager(RedisCache(fake_redis_pool), ttl_sec=settings.lease_ttl_sec)

    async def person_and_someone_else() -> None:
        while not gov.approvals.waiting():
            await asyncio.sleep(0.01)
        (key,) = keys  # the model's, seen on its first round
        instance = key.removeprefix("llm:inflight:")
        others = [f"someone-else-{i}" for i in range(4)]  # the seeded model's max_concurrency
        for other in others:
            assert await manager.try_acquire(instance_id=instance, request_id=other, max_concurrency=4)
        (approval_id,) = gov.approvals.waiting()
        r = await client.post(f"/v1/approvals/{approval_id}", headers=_headers(), json={"approved": True})
        assert r.status_code == 200, r.text
        await asyncio.sleep(0.3)
        assert len(on_the_model) == 1, "the next round waits while the model is full"
        await manager.release(instance_id=instance, request_id=others[0])

    r, _ = await asyncio.gather(client.post("/v1/chat/completions", headers=_headers(**EVENTS), json={
        "model": ALIAS, "stream": True, "messages": [{"role": "user", "content": "When is the launch?"}],
    }), asyncio.wait_for(person_and_someone_else(), 10))
    assert r.status_code == 200, r.text
    assert on_the_model == [1, 4], "the round ran in the slot that came free"
    assert await _slots_taken(fake_redis_pool) == 3, "the others' slots, still running"


# ── Taking the slot back after an approval: in turn, as a new request waits ──


class _OneSlot:
    instance_id = MODEL
    max_concurrency = 1
    weight = 1.0


def _router(manager: LeaseManager, *, wait: float, per_person: int = 4) -> RouterService:
    return RouterService(
        dao=None, cache=manager.cache, lease_manager=manager,  # type: ignore[arg-type]
        capacity_wait_sec=wait, waiting_per_person=per_person,
    )


async def _members(pool: ConnectionPool, pattern: str) -> set[str]:
    async with Redis(connection_pool=pool) as redis:
        return {m.decode() async for key in redis.scan_iter(pattern) for m in await redis.zrange(key, 0, -1)}


async def _set_aside(router: RouterService) -> RoutingDecision:
    """A request's slot, given back while a person decides on an approval (service._set_slot_aside)."""
    decision = await router.pick_and_lease(candidates=[_OneSlot()], request_id="agent", person="p-agent")  # type: ignore[list-item]
    await router.release(decision)
    return decision


@pytest.mark.anyio
async def test_a_slot_taken_back_goes_behind_a_request_that_waits(
    manager: LeaseManager, fake_redis_pool: ConnectionPool,
) -> None:
    """Someone waits for the model when the person has answered: they go first (ASVS 5.0 V2.4.1)."""
    router = _router(manager, wait=0.5)
    decision = await _set_aside(router)
    assert await manager.try_acquire(instance_id=MODEL, request_id="busy", max_concurrency=1)
    assert await manager.take_turn(candidates=[(MODEL, 1)], request_id="waiting", round_=0) is None
    await manager.release(instance_id=MODEL, request_id="busy")

    assert not await router.lease_again(decision, person="p-agent"), "the waiting request's slot"
    assert await _members(fake_redis_pool, "llm:inflight:*") == set()
    assert await _members(fake_redis_pool, "llm:slotq:*") == {"waiting"}, "only the other one still waits"
    assert await _members(fake_redis_pool, "llm:slotwait:*") == set()
    assert HELD == {}


@pytest.mark.anyio
async def test_a_slot_taken_back_waits_even_when_the_person_has_many_waiting(
    manager: LeaseManager, fake_redis_pool: ConnectionPool,
) -> None:
    """A request taking its own slot back is not refused for the person's other waiting requests."""
    router = _router(manager, wait=2, per_person=1)
    decision = await _set_aside(router)
    assert await router.waiting.join("p-agent", "another-of-theirs") == 0  # the person's one waiting request
    assert await manager.try_acquire(instance_id=MODEL, request_id="busy", max_concurrency=1)

    async def free_soon() -> None:
        await asyncio.sleep(0.3)
        await manager.release(instance_id=MODEL, request_id="busy")

    taken, _ = await asyncio.gather(router.lease_again(decision, person="p-agent"), free_soon())
    assert taken
    assert await _members(fake_redis_pool, "llm:inflight:*") == {decision.lease_id}, "the same slot member"
    assert HELD[(LeaseManager.active_key(MODEL), decision.lease_id)]() is decision, "renewed from here"
    assert await _members(fake_redis_pool, "llm:slotwait:*") == {"another-of-theirs"}
    await router.release(decision)


class _Prep:
    """The parts of a request _take_slot_back uses."""

    def __init__(self, decision: RoutingDecision) -> None:
        self.decision = decision
        self.released = True
        self.retake: asyncio.Task[bool] | None = None


class _Gateway:
    _release = GatewayService._release  # noqa: SLF001

    def __init__(self, router: RouterService) -> None:
        self.router = router


@pytest.mark.anyio
async def test_a_client_that_leaves_while_its_slot_is_taken_back_leaves_nothing_behind(
    manager: LeaseManager, fake_redis_pool: ConnectionPool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Keep-alives go out while it waits; when the client leaves, its place in the queues goes too."""
    monkeypatch.setattr(settings, "governance_approval_keepalive_s", 0.05)
    router = _router(manager, wait=5)
    req = _Prep(await _set_aside(router))
    assert await manager.try_acquire(instance_id=MODEL, request_id="busy", max_concurrency=1)

    waiting = GatewayService._take_slot_back(_Gateway(router), req, "p-agent")  # type: ignore[arg-type]  # noqa: SLF001
    assert await waiting.__anext__() == gov.KEEPALIVE
    assert req.decision.lease_id in await _members(fake_redis_pool, "llm:slotq:*")
    await waiting.aclose()
    await asyncio.sleep(0.2)  # the wait's clean-up runs in its own task, shielded

    assert await _members(fake_redis_pool, "llm:slotq:*") == set()
    assert await _members(fake_redis_pool, "llm:slotwait:*") == set()
    assert await _members(fake_redis_pool, "llm:inflight:*") == {"busy"}
    assert req.released, "it holds no slot, so the request's end gives none back"


@pytest.mark.anyio
async def test_a_slot_taken_back_is_given_back_at_the_end(
    manager: LeaseManager, fake_redis_pool: ConnectionPool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Once the slot is back, the request holds it again, and its end releases it (service._release)."""
    monkeypatch.setattr(settings, "governance_approval_keepalive_s", 0.05)
    router = _router(manager, wait=5)
    req = _Prep(await _set_aside(router))
    assert await manager.try_acquire(instance_id=MODEL, request_id="busy", max_concurrency=1)

    async def free_soon() -> None:
        await asyncio.sleep(0.2)
        await manager.release(instance_id=MODEL, request_id="busy")

    async def drain() -> list[bytes]:
        return [chunk async for chunk in GatewayService._take_slot_back(_Gateway(router), req, "p-agent")]  # type: ignore[arg-type]  # noqa: SLF001

    sent, _ = await asyncio.gather(drain(), free_soon())
    assert sent and set(sent) == {gov.KEEPALIVE}
    assert not req.released
    assert await _members(fake_redis_pool, "llm:inflight:*") == {req.decision.lease_id}
    await router.release(req.decision)


# ── After the blind review of the merge ─────────────────────────────


@pytest.mark.anyio
async def test_a_request_stopped_while_leaving_its_place_gives_its_new_slot_back(
    manager: LeaseManager, fake_redis_pool: ConnectionPool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancelled after it took a slot, while it leaves the person's set: the slot goes back at once."""
    router = _router(manager, wait=2)
    assert await manager.try_acquire(instance_id=MODEL, request_id="busy", max_concurrency=1)
    leaving, go_on = asyncio.Event(), asyncio.Event()
    leave = router.waiting.leave

    async def slow_leave(person: str, request_id: str) -> None:
        leaving.set()
        await go_on.wait()
        await leave(person, request_id)

    monkeypatch.setattr(router.waiting, "leave", slow_leave)
    task = asyncio.create_task(
        router.pick_and_lease(candidates=[_OneSlot()], request_id="r", person="p"),  # type: ignore[list-item]
    )
    await asyncio.sleep(0.2)  # it waits in turn
    await manager.release(instance_id=MODEL, request_id="busy")
    await asyncio.wait_for(leaving.wait(), 2)  # it took the slot and now leaves the person's set
    task.cancel()
    await asyncio.sleep(0.05)
    go_on.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0.1)
    assert await _members(fake_redis_pool, "llm:inflight:*") == set()
    assert await _members(fake_redis_pool, "llm:slotwait:*") == set()
    assert HELD == {}


@pytest.mark.anyio
async def test_a_slot_released_and_taken_again_during_a_renewal_stays_held(
    manager: LeaseManager, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A renewal that ran between the release and the retake answers its id as gone: the new hold stays."""
    holder = _Holder()
    assert await _take(manager, "again", holder)
    real = manager.cache.eval_lua

    async def retaken_meanwhile(script: str, *args: Any) -> Any:
        if script is not RENEW_LUA:
            return await real(script, *args)
        await manager.release(instance_id=MODEL, request_id="again")
        answer = await real(script, *args)
        assert await _take(manager, "again", holder)  # taken back before the renewal reads its answer
        return answer

    monkeypatch.setattr(manager.cache, "eval_lua", retaken_meanwhile)
    assert await manager.renew() == 0
    assert HELD[(LeaseManager.active_key(MODEL), "again")]() is holder


@pytest.mark.anyio
async def test_one_instance_failing_does_not_stop_the_others_renewal(
    manager: LeaseManager, monkeypatch: pytest.MonkeyPatch,
) -> None:
    held = [_Holder(), _Holder()]
    assert await manager.try_acquire(instance_id="instance-bad", request_id="x", max_concurrency=1, holder=held[0])
    assert await manager.try_acquire(instance_id=MODEL, request_id="y", max_concurrency=1, holder=held[1])
    real = manager.cache.eval_lua
    renewed: list[str] = []

    async def one_fails(script: str, numkeys: int, key: str, *args: Any) -> Any:
        if script is RENEW_LUA:
            if key == LeaseManager.active_key("instance-bad"):
                raise RuntimeError("WRONGTYPE")
            renewed.append(key)
        return await real(script, numkeys, key, *args)

    monkeypatch.setattr(manager.cache, "eval_lua", one_fails)
    assert await manager.renew() == 0
    assert renewed == [LeaseManager.active_key(MODEL)]


def test_the_renewal_period_is_at_least_a_second() -> None:
    with pytest.raises(ValidationError):
        Settings(lease_renew_sec=0)


@pytest.mark.anyio
async def test_a_retake_that_fails_lets_the_answer_go_on(
    manager: LeaseManager, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """Redis failing while the slot is taken back: the answer goes on without a slot, and the log says so."""
    router = _router(manager, wait=1)
    req = _Prep(await _set_aside(router))

    async def broken(decision: RoutingDecision, *, person: str | None = None) -> bool:
        raise RuntimeError("redis down")

    monkeypatch.setattr(router, "lease_again", broken)
    with caplog.at_level(logging.WARNING):
        sent = [c async for c in GatewayService._take_slot_back(_Gateway(router), req, "p-agent")]  # type: ignore[arg-type]  # noqa: SLF001
    assert sent == []
    assert req.released
    assert "goes on uncounted" in caplog.text


# ── After the second review ─────────────────────────────────────────


@pytest.mark.anyio
async def test_the_requests_end_stops_a_slot_still_being_taken_back(
    manager: LeaseManager, fake_redis_pool: ConnectionPool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The client left while a keep-alive was on its way: the request's end stops the wait, so no slot is taken."""
    monkeypatch.setattr(settings, "governance_approval_keepalive_s", 0.05)
    router = _router(manager, wait=5)
    gateway = _Gateway(router)
    req = _Prep(await _set_aside(router))
    assert await manager.try_acquire(instance_id=MODEL, request_id="busy", max_concurrency=1)

    waiting = GatewayService._take_slot_back(gateway, req, "p-agent")  # type: ignore[arg-type]  # noqa: SLF001
    assert await waiting.__anext__() == gov.KEEPALIVE  # suspended here, not closed
    await GatewayService._release(gateway, req)  # type: ignore[arg-type]  # noqa: SLF001
    await manager.release(instance_id=MODEL, request_id="busy")
    await asyncio.sleep(0.3)

    assert await _members(fake_redis_pool, "llm:inflight:*") == set()
    assert await _members(fake_redis_pool, "llm:slotq:*") == set()
    assert await _members(fake_redis_pool, "llm:slotwait:*") == set()
    assert req.released
    await waiting.aclose()


@pytest.mark.anyio
async def test_a_failing_release_while_a_person_decides_lets_the_answer_go_on(
    manager: LeaseManager, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    router = _router(manager, wait=1)
    req = _Prep(await router.pick_and_lease(candidates=[_OneSlot()], request_id="agent"))  # type: ignore[list-item]
    req.released = False

    async def broken(decision: RoutingDecision) -> None:
        raise RuntimeError("redis down")

    monkeypatch.setattr(router, "release", broken)
    with caplog.at_level(logging.WARNING):
        assert await GatewayService._set_slot_aside(_Gateway(router), req)  # type: ignore[arg-type]  # noqa: SLF001
    assert req.released
    assert "during an approval failed" in caplog.text


@pytest.mark.anyio
async def test_a_renewal_round_that_hangs_does_not_hold_up_the_next(
    fake_redis_pool: ConnectionPool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rounds: list[float] = []

    async def renew(self: LeaseManager, *, stalled_after_sec: float = 15.0) -> int:
        rounds.append(time.monotonic())
        if len(rounds) == 1:
            await asyncio.sleep(3600)  # Redis not answering
        return 0

    monkeypatch.setattr(LeaseManager, "renew", renew)
    loop = asyncio.create_task(renew_loop(RedisCache(fake_redis_pool), ttl_sec=TTL, every_sec=0.1))
    await asyncio.sleep(1.6)
    loop.cancel()
    with pytest.raises(asyncio.CancelledError):
        await loop
    assert len(rounds) >= 2
