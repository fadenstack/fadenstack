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
from faden_gateway.services.gateway import lease
from faden_gateway.services.gateway.llm_adapter import LLMAdapter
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


async def _ask(app: FastAPI, body: dict[str, Any], *, leave: asyncio.Event) -> None:
    """One request from a client that disconnects once *leave* is set, as uvicorn tells an application."""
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
            leave.set()  # a streamed answer's reader leaves once it has read a little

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
