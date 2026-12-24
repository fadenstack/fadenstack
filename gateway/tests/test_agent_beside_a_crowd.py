"""An agent's steps, sent one after another, beside more chats than the model has slots.

A 20-step tool-calling run of one person, beside a second person who keeps more chats going than the
model has slots, and a third person's single chat. With the defaults of the slot wait, the per-person
cap and the database pool timeout, every step is answered, each in its turn and within the wait.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from pathlib import Path
from typing import Any

import jwt
import pytest
from fastapi import FastAPI
from httpx import AsyncClient, Response
from redis.asyncio import ConnectionPool
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine
from sqlalchemy.pool import AsyncAdaptedQueuePool

from faden_gateway.db.dependencies import get_db_session
from faden_gateway.db.meta import meta
from faden_gateway.db.models.gateway import LLMProviderInstance, ProviderType, TenantLLMPolicy
from faden_gateway.services.gateway.lease import LeaseManager, WaitingPeople, person_of
from faden_gateway.services.gateway.llm_adapter import CompletionResult, LLMAdapter
from faden_gateway.services.gateway.routing import RouterService
from faden_gateway.services.gateway.service import _BACKGROUND
from faden_gateway.settings import settings
from tests.test_gateway_pipeline_combined import ALIAS, TEST_JWT_SECRET, _Observability, _seed
from tests.test_slot_turns import _size
from tests.test_slot_wait_db_pool import _client

log = logging.getLogger(__name__)

SLOTS = 2
ANSWER_SEC = 0.2
STEPS = 20
CROWD = 8  # chats the second person keeps going at once: more than the slots and the cap together
TRY_AGAIN_SEC = 0.05  # the crowd tries again sooner than Retry-After says, to keep the model busy
AGENT, CROWD_USER, OTHER = "agent-user", "crowd-user", "other-user"
TOOL = {"type": "function", "function": {
    "name": "lookup", "description": "Look a word up.",
    "parameters": {"type": "object", "properties": {"word": {"type": "string"}}, "required": ["word"]},
}}


def _auth(user: str) -> dict[str, str]:
    token = jwt.encode({"sub": user, "tenant_id": "tenant-a"}, TEST_JWT_SECRET, algorithm="HS256")
    return {"Authorization": f"Bearer {token}", "X-Request-Id": str(uuid.uuid4())}


async def _model(self: LLMAdapter, *, payload: dict[str, Any], **_: Any) -> CompletionResult:
    """Answers after ANSWER_SEC: a tool call while the agent has steps left, then text."""
    await asyncio.sleep(ANSWER_SEC)
    done = sum(1 for m in payload["messages"] if m.get("role") == "tool")
    if payload.get("tools") and done < STEPS - 1:
        message: dict[str, Any] = {"role": "assistant", "content": None, "tool_calls": [{
            "id": f"call-{done}", "type": "function",
            "function": {"name": "lookup", "arguments": json.dumps({"word": f"w{done}"})},
        }]}
        finish = "tool_calls"
    else:
        message, finish = {"role": "assistant", "content": "ok"}, "stop"
    return CompletionResult(status_code=200, payload={
        "id": "c", "object": "chat.completion", "model": ALIAS,
        "choices": [{"index": 0, "message": message, "finish_reason": finish}],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
    })


async def _small_pool(app: FastAPI, tmp_path: Path) -> tuple[AsyncEngine, uuid.UUID]:
    """The gateway on a pool of two connections that waits the default pool timeout, for a model of SLOTS."""
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'gateway.db'}",
        poolclass=AsyncAdaptedQueuePool, pool_size=2, max_overflow=0, pool_timeout=settings.db_pool_timeout,
    )
    async with engine.begin() as conn:
        await conn.run_sync(meta.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with sessions() as s:
        instance_id = await _seed(s, provider=ProviderType.VLLM, pii=None)
        model = update(LLMProviderInstance).where(LLMProviderInstance.id == instance_id)
        await s.execute(model.values(max_concurrency=SLOTS))
        # The tenant's own request limits stay out of the way: this is about the model's slots.
        await s.execute(update(TenantLLMPolicy).values(rpm_limit=1_000_000, tpm_limit=1_000_000_000))
        await s.commit()
    app.dependency_overrides.pop(get_db_session)
    app.state.db_session_factory = sessions
    app.state.gateway_observability = _Observability()
    return engine, instance_id


class _Run:
    """The three people's requests, and when each one asked for a slot and got it."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.slots: dict[str, tuple[str | None, float, float]] = {}  # request id: person, asked, got
        self.stop = asyncio.Event()
        self.agent_started = asyncio.Event()
        self.answered = 0
        self.refused: dict[str, int] = {}
        self.retry_after: set[str] = set()
        take = RouterService.pick_and_lease

        async def timed(router: RouterService, **kw: Any) -> Any:
            asked = time.monotonic()
            decision = await take(router, **kw)
            self.slots[kw["request_id"]] = (kw.get("person"), asked, time.monotonic())
            return decision

        monkeypatch.setattr(RouterService, "pick_and_lease", timed)

    def waits(self, user: str) -> list[float]:
        person = person_of("tenant-a", user)
        return [got - asked for who, asked, got in self.slots.values() if who == person]

    async def chat(self, c: AsyncClient, user: str) -> Response:
        return await c.post("/v1/chat/completions", headers=_auth(user), json={
            "model": ALIAS, "messages": [{"role": "user", "content": "hi"}],
        })

    async def crowd(self, c: AsyncClient) -> None:
        while not self.stop.is_set():
            r = await self.chat(c, CROWD_USER)
            if r.status_code == 200:
                self.answered += 1
                continue
            code = r.json()["error"]["code"]
            self.refused[code] = self.refused.get(code, 0) + 1
            self.retry_after.add(r.headers.get("Retry-After", ""))
            await asyncio.sleep(TRY_AGAIN_SEC)

    async def agent(self, c: AsyncClient) -> list[Response]:
        messages: list[dict[str, Any]] = [{"role": "user", "content": "Look up twenty words."}]
        replies: list[Response] = []
        for _ in range(STEPS):
            r = await c.post("/v1/chat/completions", headers=_auth(AGENT), json={
                "model": ALIAS, "messages": messages, "tools": [TOOL],
            })
            replies.append(r)
            if r.status_code != 200:
                break
            reply = r.json()["choices"][0]["message"]
            calls = reply.get("tool_calls") or []
            messages.append({"role": "assistant", "content": reply.get("content"), "tool_calls": calls}
                            if calls else {"role": "assistant", "content": reply.get("content")})
            messages += [{"role": "tool", "tool_call_id": call["id"], "content": "found"} for call in calls]
            if len(replies) == 3:
                self.agent_started.set()
        return replies

    async def other(self, c: AsyncClient) -> Response:
        await self.agent_started.wait()
        return await self.chat(c, OTHER)


@pytest.mark.anyio
async def test_an_agent_run_beside_a_crowd_of_chats_gets_every_step_answered_in_its_turn(
    fastapi_app: FastAPI, fake_redis_pool: ConnectionPool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine, instance_id = await _small_pool(fastapi_app, tmp_path)
    monkeypatch.setattr(LLMAdapter, "completion", _model)
    run = _Run(monkeypatch)
    earlier = set(_BACKGROUND)
    try:
        async with _client(fastapi_app, timeout=60.0) as c:
            crowd = [asyncio.ensure_future(run.crowd(c)) for _ in range(CROWD)]
            await asyncio.sleep(1.0)  # the crowd fills the slots and the queue first
            steps, other = await asyncio.gather(run.agent(c), run.other(c))
            run.stop.set()
            await asyncio.gather(*crowd)
        ours = set(_BACKGROUND) - earlier
        if ours:
            await asyncio.wait(ours, timeout=10)
    finally:
        await engine.dispose()

    assert [r.status_code for r in steps] == [200] * STEPS, [r.text for r in steps if r.status_code != 200]
    assert steps[-1].json()["choices"][0]["message"]["content"] == "ok"
    assert other.status_code == 200, other.text
    agent_waits, crowd_waits = run.waits(AGENT), run.waits(CROWD_USER)
    assert len(agent_waits) == STEPS
    assert max(agent_waits) <= settings.capacity_wait_sec, agent_waits
    # In turn: a step goes before the crowd's second, third and fourth waiting chats, so it waits
    # far less than the crowd does. Behind them, in the order they came, it would wait as long.
    agent_mean, crowd_mean = sum(agent_waits) / STEPS, sum(crowd_waits) / len(crowd_waits)
    assert agent_mean < crowd_mean / 2, (agent_mean, crowd_mean)

    assert run.answered > 0
    assert set(run.refused) == {"too_many_waiting"}, run.refused  # the cap; no pool time-out, no 503
    assert run.retry_after == {"5"}
    people = (person_of("tenant-a", u) for u in (AGENT, CROWD_USER, OTHER))
    for key in (*LeaseManager.queue_keys(instance_id), *(WaitingPeople.key(p) for p in people)):
        assert await _size(fake_redis_pool, key) == 0, key
    log.info(
        "slot wait of the agent's steps: max %.2f s, mean %.2f s; of the crowd's chats: mean %.2f s; "
        "crowd answered %d, refused %s",
        max(agent_waits), agent_mean, crowd_mean, run.answered, run.refused,
    )
