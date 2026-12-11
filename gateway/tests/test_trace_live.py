"""Live steps (services/gateway/trace_live.py): published only while watched, in the stored form, never text.

ASVS 5.0 V16.2.5 (no prompt text in a published event), V8.2.2 (each event names its tenant and user, so the
backend can check who may see it).
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from fakeredis import FakeServer
from fakeredis.aioredis import FakeRedis
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from faden_gateway.db.models.gateway import ProviderType
from faden_gateway.services.gateway import trace_live
from faden_gateway.services.gateway.trace_live import WATCH_CHANNEL, WATCH_TTL, TraceLive, channel
from faden_gateway.services.gateway.trace_steps import TraceRecorder
from tests.test_gateway_knowledge_tools import CAN_CALL_TOOLS, _call, _Knowledge, _Model, _say
from tests.test_gateway_pipeline_combined import _Observability, _seed
from tests.test_trace_steps import _chat

pytestmark = pytest.mark.anyio


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


async def _events(sub: Any, *, wait: float = 0.3) -> list[dict[str, Any]]:
    """What arrived on *sub* until nothing more came for *wait* seconds."""
    loop = asyncio.get_running_loop()
    out: list[dict[str, Any]] = []
    deadline = loop.time() + wait
    while (left := deadline - loop.time()) > 0:
        try:
            message = await asyncio.wait_for(sub.get_message(ignore_subscribe_messages=True, timeout=left), left)
        except TimeoutError:
            break
        if message is None:
            await asyncio.sleep(0.01)
            continue
        out.append(json.loads(message["data"]))
        deadline = loop.time() + wait
    return out


async def _subscribed(redis: FakeRedis, trace_id: str) -> Any:
    sub = redis.pubsub()
    await sub.subscribe(channel(trace_id))
    return sub


async def _settled() -> None:
    for _ in range(5):
        await asyncio.sleep(0.02)


SERVER = FakeServer()


@pytest.fixture
def redis() -> FakeRedis:
    return FakeRedis(server=SERVER)


async def test_a_request_nobody_watches_publishes_nothing(redis: FakeRedis) -> None:
    live = TraceLive()
    await live.start(redis)
    try:
        sub = await _subscribed(redis, "t1")
        rec = TraceRecorder(stream=True)
        live.register("t1", rec, tenant_id="default", user_id="u1")
        rec.end(rec.start("model.call"), attrs={"tokens": 5})
        rec.finish(status_code=200)
        assert await _events(sub) == []
    finally:
        await live.stop()


async def test_a_watched_request_sends_a_snapshot_each_change_and_its_stored_steps_at_the_end(
    redis: FakeRedis,
) -> None:
    live = TraceLive()
    await live.start(redis)
    try:
        sub = await _subscribed(redis, "t1")
        rec = TraceRecorder(stream=True)
        call = rec.start("model.call")
        live.register("t1", rec, tenant_id="default", user_id="u1")
        await redis.publish(WATCH_CHANNEL, json.dumps({"op": "watch", "trace_id": "t1"}))
        await _settled()
        rec.end(call, attrs={"tokens": 5, "prompt": "When is the launch?"})
        steps = rec.finish(status_code=200, finish_reason="stop")
        events = await _events(sub)
    finally:
        await live.stop()

    kinds = [e["type"] for e in events]
    assert kinds[0] == "snapshot" and kinds[-1] == "done" and "step" in kinds
    assert all((e["tenant_id"], e["user_id"]) == ("default", "u1") for e in events)
    snapshot = events[0]["steps"]
    assert [s["status"] for s in snapshot] == ["running", "running"], "the model call was still running"
    ended = next(e["step"] for e in events if e["type"] == "step" and e["step"]["kind"] == "model.call")
    assert (ended["status"], ended["attrs"]) == ("ok", {"tokens": 5})
    assert events[-1]["steps"] == steps
    assert "launch" not in json.dumps(events), "only the stored form goes out"


async def test_a_watch_that_comes_first_is_served_when_the_request_starts(redis: FakeRedis) -> None:
    live = TraceLive()
    await live.start(redis)
    try:
        sub = await _subscribed(redis, "t1")
        live.watch("t1")
        live.register("t1", TraceRecorder(), tenant_id="default", user_id="u1")
        events = await _events(sub)
    finally:
        await live.stop()
    assert [e["type"] for e in events] == ["snapshot"]


async def test_a_watch_ends_without_renewal(redis: FakeRedis) -> None:
    clock = _Clock()
    live = TraceLive(clock=clock)
    await live.start(redis)
    try:
        sub = await _subscribed(redis, "t1")
        rec = TraceRecorder()
        live.register("t1", rec, tenant_id="default", user_id="u1")
        live.watch("t1")
        assert [e["type"] for e in await _events(sub)] == ["snapshot"]
        clock.now += WATCH_TTL + 1
        rec.end(rec.start("model.call"))
        assert await _events(sub) == []
        live.watch("t1")
        assert [e["type"] for e in await _events(sub)] == ["snapshot"], "renewed"
    finally:
        await live.stop()


async def test_only_the_worker_running_the_request_publishes(redis: FakeRedis) -> None:
    a, b = TraceLive(), TraceLive()
    await a.start(redis)
    await b.start(FakeRedis(server=SERVER))
    try:
        sub = await _subscribed(redis, "t1")
        rec = TraceRecorder()  # the request holds its recorder; the live list only refers to it
        a.register("t1", rec, tenant_id="default", user_id="u1")
        await redis.publish(WATCH_CHANNEL, json.dumps({"op": "watch", "trace_id": "t1"}))
        events = await _events(sub)
    finally:
        await a.stop()
        await b.stop()
    assert [e["type"] for e in events] == ["snapshot"]


async def test_a_full_queue_drops_events_and_sends_the_trace_whole_again() -> None:
    live = TraceLive()
    live._queue = asyncio.Queue(maxsize=1)  # noqa: SLF001 - no publisher: the queue fills
    live._redis = object()  # noqa: SLF001
    rec = TraceRecorder()
    live.register("t1", rec, tenant_id="default", user_id="u1")
    live.watch("t1")  # the snapshot fills the queue
    rec.start("model.call")
    assert live.dropped == 1
    live._queue.get_nowait()  # noqa: SLF001
    rec.start("tools.loop")
    _, payload = live._queue.get_nowait()  # noqa: SLF001
    assert json.loads(payload)["type"] == "snapshot", "the lost step comes with the whole trace"


@pytest.mark.parametrize("data", [
    "not json", json.dumps([1]), json.dumps({"op": "watch"}), json.dumps({"op": "watch", "trace_id": "a b"}),
    json.dumps({"op": "watch", "trace_id": "x" * 129}), json.dumps({"op": "other", "trace_id": "t1"}),
    json.dumps({"op": "watch", "trace_id": "t1\n"}),
])
def test_a_watch_message_it_cannot_read_is_ignored(data: str) -> None:
    live = TraceLive()
    live._on_watch_message(data)  # noqa: SLF001
    assert live._watched == {}  # noqa: SLF001


async def test_a_second_request_under_a_running_ones_id_cannot_take_its_live_view(redis: FakeRedis) -> None:
    # A client picks its request id, and the trace id follows it (ASVS 5.0 V8.2.2).
    live = TraceLive()
    await live.start(redis)
    try:
        sub = await _subscribed(redis, "t1")
        first, second = TraceRecorder(), TraceRecorder()
        live.register("t1", first, tenant_id="default", user_id="u1")
        live.register("t1", second, tenant_id="default", user_id="u2")
        live.watch("t1")
        second.end(second.start("model.call"))
        first.end(first.start("model.call"))
        first.finish(status_code=200)
        events = await _events(sub)
    finally:
        await live.stop()

    assert second.watcher is None
    kinds = [e["type"] for e in events]
    assert kinds[0] == "snapshot" and kinds[-1] == "done" and set(kinds[1:-1]) == {"step"}
    assert {e["user_id"] for e in events} == {"u1"}


async def test_a_request_that_is_gone_is_no_longer_watchable(redis: FakeRedis) -> None:
    live = TraceLive()
    await live.start(redis)
    try:
        sub = await _subscribed(redis, "t1")
        live.register("t1", TraceRecorder(), tenant_id="default", user_id="u1")  # nothing holds it
        live.watch("t1")
        assert await _events(sub) == []
    finally:
        await live.stop()


def test_a_watcher_that_fails_is_dropped_and_the_request_goes_on() -> None:
    rec = TraceRecorder()

    def broken(*_: object) -> None:
        raise RuntimeError("boom")

    rec.watcher = broken
    rec.end(rec.start("model.call"))
    assert rec.watcher is None
    assert rec.finish(status_code=200)[-1]["kind"] == "response"


async def test_without_redis_nothing_is_watchable() -> None:
    live = TraceLive()
    await live.start(None)
    rec = TraceRecorder()
    live.register("t1", rec, tenant_id="default", user_id="u1")
    assert rec.watcher is None and not live.enabled


@pytest.mark.parametrize("stream", [False, True])
async def test_a_watched_chat_streams_its_steps_without_prompt_or_answer_text(  # noqa: PLR0917
    stream: bool, redis: FakeRedis, fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _seed(db_session, provider=ProviderType.VLLM, pii=None, node_metadata=CAN_CALL_TOOLS)
    fastapi_app.state.gateway_observability = _Observability()  # its trace id is "t"
    _Knowledge(monkeypatch)
    _Model(monkeypatch, _call("knowledge_search", {"query": "launch date"}), _say("On 5 May [handbook.pdf]."))
    await trace_live.live.start(redis)
    try:
        sub = await _subscribed(redis, "t")
        trace_live.live.watch("t")
        r = await _chat(client, stream=stream)
        assert r.status_code == 200, r.text
        events = await _events(sub)
    finally:
        await trace_live.live.stop()

    assert events[0]["type"] == "snapshot" and events[-1]["type"] == "done"
    kinds = {s["kind"] for s in events[-1]["steps"]}
    assert {"model.call", "tools.loop", "tool.call", "response"} <= kinds
    sent = json.dumps(events)
    for text in ("launch", "Alice", "handbook", "5 May"):
        assert text not in sent, text
