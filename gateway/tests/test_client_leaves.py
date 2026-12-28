"""A client that leaves stops its answer: the call to the model is closed, the slot is free, the row says 499.

A whole answer sends nothing until it is done, so the gateway never noticed a client that had left: the
model wrote on for nobody, on a slot others waited for, and the row came long after the client was gone.
A stream was stopped (Starlette listens for the disconnect), but its row read as a 200.

``httpx``'s ASGI transport cannot leave early; these tests drive the application as uvicorn does, with a
client that disconnects while the model is still writing (ASGI spec 2.3).
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from fastapi import FastAPI
from redis.asyncio import ConnectionPool, Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from faden_gateway.db.models.gateway import LLMGatewayRequestLog, ProviderType
from faden_gateway.services.cache.redis import RedisCache
from faden_gateway.services.gateway import lease
from faden_gateway.services.gateway.lease import LeaseManager
from faden_gateway.services.gateway.llm_adapter import LLMAdapter
from faden_gateway.services.gateway.usage import estimated_usage
from faden_gateway.settings import settings
from tests.test_gateway_knowledge_tools import CAN_CALL_TOOLS, _call, _whole
from tests.test_gateway_pipeline_combined import ALIAS, _chunk, _Observability, _seed, _token
from tests.test_gateway_stream_finish import _record_the_saving, _until

HELD = lease._HELD  # noqa: SLF001 - the slots this worker renews
QUESTION = [{"role": "user", "content": "When is the launch? " * 20}]


class _Writing:
    """A model that writes until it is stopped; it says when it has started, and whether it was stopped."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.started = asyncio.Event()
        self.stopped = False
        model = self

        async def completion(self: LLMAdapter, **kwargs: Any) -> Any:  # noqa: ARG001
            model.started.set()
            if kwargs.get("stream"):
                return model.pieces()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                model.stopped = True
                raise

        monkeypatch.setattr(LLMAdapter, "completion", completion)

    async def pieces(self) -> Any:
        try:
            yield _chunk("The launch ")
            yield _chunk("is on ")
            await asyncio.Event().wait()
        except (asyncio.CancelledError, GeneratorExit):
            self.stopped = True
            raise


async def _ask(app: FastAPI, body: dict[str, Any], *, leave: asyncio.Event, taking: asyncio.Event | None = None) -> None:
    """One request from a client that disconnects once *leave* is set, as uvicorn tells an application.

    With *taking*: a stream's reader that takes nothing after a little until *taking* is set, and stays.
    """
    raw = json.dumps(body).encode()
    asked = False

    async def receive() -> dict[str, Any]:
        nonlocal asked
        if not asked:
            asked = True
            return {"type": "http.request", "body": raw, "more_body": False}
        await leave.wait()
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        if message["type"] == "http.response.body" and b"is on" in message.get("body", b""):
            if taking is None:
                leave.set()  # a streamed answer's reader leaves once it has read a little
            else:
                await taking.wait()

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/v1/chat/completions",
        "raw_path": b"/v1/chat/completions",
        "query_string": b"",
        "root_path": "",
        "headers": [
            (b"host", b"test"),
            (b"content-type", b"application/json"),
            (b"content-length", str(len(raw)).encode()),
            (b"authorization", f"Bearer {_token()}".encode()),
        ],
        "client": ("127.0.0.1", 50000),
        "server": ("test", 80),
    }
    await app(scope, receive, send)


async def _slots_taken(pool: ConnectionPool) -> int:
    async with Redis(connection_pool=pool) as redis:
        return sum([await redis.zcard(key) async for key in redis.scan_iter("llm:inflight:*")])


async def _row(db: AsyncSession) -> LLMGatewayRequestLog:
    return (await db.execute(select(LLMGatewayRequestLog))).scalar_one()


@pytest.fixture
async def model(fastapi_app: FastAPI, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> _Writing:
    await _seed(db_session, provider=ProviderType.VLLM, pii=None)
    fastapi_app.state.gateway_observability = _Observability()
    return _Writing(monkeypatch)


@pytest.mark.anyio
async def test_a_client_that_leaves_a_whole_answer_stops_it(
    model: _Writing, fastapi_app: FastAPI, db_session: AsyncSession, fake_redis_pool: ConnectionPool,
) -> None:
    leave = asyncio.Event()
    asking = asyncio.ensure_future(_ask(fastapi_app, {"model": ALIAS, "messages": QUESTION}, leave=leave))
    await asyncio.wait_for(model.started.wait(), 5)
    assert await _slots_taken(fake_redis_pool) == 1

    leave.set()
    await asyncio.wait_for(asking, 5)

    assert model.stopped, "the call to the model is closed"
    assert await _slots_taken(fake_redis_pool) == 0
    assert HELD == {}
    row = await _row(db_session)
    assert (row.status_code, row.error_code) == (499, "client_closed")
    # What the model was sent is booked; what it wrote by then is not known.
    assert row.usage_source == "estimated"
    assert row.prompt_tokens > 0
    assert row.completion_tokens == 0


@pytest.mark.anyio
async def test_a_client_that_leaves_a_stream_is_logged_as_gone_with_what_it_read(
    model: _Writing, fastapi_app: FastAPI, db_session: AsyncSession, fake_redis_pool: ConnectionPool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[str] = []
    _record_the_saving(monkeypatch, seen)

    await asyncio.wait_for(
        _ask(fastapi_app, {"model": ALIAS, "stream": True, "messages": QUESTION}, leave=asyncio.Event()), 5,
    )
    await _until(lambda: "logged" in seen)

    assert model.stopped, "the call to the model is closed"
    assert await _slots_taken(fake_redis_pool) == 0
    row = await _row(db_session)
    assert (row.status_code, row.error_code) == (499, "client_closed")
    assert row.usage_source == "estimated"
    assert row.prompt_tokens > 0
    assert row.completion_tokens > 0, "the answer as far as it went"


@pytest.mark.anyio
async def test_a_stream_whose_client_takes_nothing_is_not_renewed_while_it_waits(
    model: _Writing, fastapi_app: FastAPI, fake_redis_pool: ConnectionPool,
) -> None:
    """A reader that takes a byte now and then held its slot for good; now it is left to run out (lease.ClientWait)."""
    leave, taking = asyncio.Event(), asyncio.Event()
    body = {"model": ALIAS, "stream": True, "messages": QUESTION}
    asking = asyncio.ensure_future(_ask(fastapi_app, body, leave=leave, taking=taking))

    def waiting_since() -> float | None:
        holders = [ref() for ref in HELD.values()]
        return holders[0].client_wait.since if len(holders) == 1 else None  # type: ignore[union-attr]

    await _until(lambda: waiting_since() is not None)
    assert waiting_since() is not None, "it waits on its client from the piece it has not taken"
    ((key, slot),) = HELD
    async with Redis(connection_pool=fake_redis_pool) as redis:
        before = await redis.zscore(key, slot)
        await asyncio.sleep(0.1)
        await LeaseManager(RedisCache(fake_redis_pool), ttl_sec=settings.lease_ttl_sec).renew(stalled_after_sec=0.05)
        assert await redis.zscore(key, slot) == before, "not renewed while its client takes nothing"

    taking.set()
    await _until(lambda: waiting_since() is None)
    assert waiting_since() is None and len(HELD) == 1, "taken: it waits on the model again, and keeps its slot"
    leave.set()
    await asyncio.wait_for(asking, 5)
    assert HELD == {}


@pytest.mark.anyio
async def test_a_client_that_leaves_during_a_tool_round_is_booked_on_every_round(
    fastapi_app: FastAPI, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The first round asks for a tool (5 in, 3 out, as the model said); the client leaves during the second.

    Only the first round's text was booked, not the rounds the model had processed.
    """
    await _seed(db_session, provider=ProviderType.VLLM, pii=None, node_metadata=CAN_CALL_TOOLS)
    fastapi_app.state.gateway_observability = _Observability()
    sent: list[dict[str, Any]] = []
    second = asyncio.Event()

    async def completion(self: LLMAdapter, **kwargs: Any) -> Any:  # noqa: ARG001
        sent.append(kwargs["payload"])
        if len(sent) == 1:
            return _whole(*_call("current_time", {}))
        second.set()
        await asyncio.Event().wait()  # the second round runs until the client leaves
        return None

    monkeypatch.setattr(LLMAdapter, "completion", completion)
    leave = asyncio.Event()
    asking = asyncio.ensure_future(_ask(fastapi_app, {"model": ALIAS, "messages": QUESTION}, leave=leave))
    await asyncio.wait_for(second.wait(), 5)
    leave.set()
    await asyncio.wait_for(asking, 5)

    row = await _row(db_session)
    assert (row.status_code, row.usage_source) == (499, "estimated")
    # The first round's own counts, and an estimate of what the second was sent: all of the first and more.
    assert row.completion_tokens == 3
    assert row.prompt_tokens >= 5 + estimated_usage(sent[0]["messages"], None).prompt_tokens


def test_rounds_without_counts_are_estimated_with_their_tool_calls() -> None:
    """A round's tool calls are what it wrote: they count as its answer, not as nothing."""
    from faden_gateway.services.gateway.service import _left_usage  # noqa: PLC0415

    asked = [{"role": "user", "content": "x" * 400}]
    sent = estimated_usage(asked, None).prompt_tokens
    calls = {"choices": [{"message": {"role": "assistant", "content": None, "tool_calls": [
        {"id": "c1", "type": "function", "function": {"name": "find", "arguments": "y" * 396}},
    ]}}]}
    reported = {"choices": [], "usage": {"prompt_tokens": 7, "completion_tokens": 2, "total_tokens": 9}}
    usage, source = _left_usage(asked, calls, [({"messages": asked}, reported), ({"messages": asked}, None)])
    # The first round estimated (its 400 characters of tool call: 100 out), the second as it said, the third
    # on its way: what it was sent.
    assert (usage.prompt_tokens, usage.completion_tokens, source) == (sent + 7 + sent, 100 + 2, "estimated")
    assert _left_usage(asked, reported, [])[1] == "provider", "only counts the model gave are the provider's"
