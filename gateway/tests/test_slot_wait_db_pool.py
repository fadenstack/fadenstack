"""A request that waits on another service or for a model slot holds no pooled database connection.

The request's session commits before the provider's name lookups, an installed input check, the PII scan and
the wait for a model slot. Beside the skills and knowledge lookups, the session step commits when it is done
(ASVS 5.0 V15.2.2).
"""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import AsyncAdaptedQueuePool

from faden_gateway.db.dependencies import get_db_session
from faden_gateway.db.meta import meta
from faden_gateway.db.models.gateway import LLMGatewayRequestLog, LLMProviderInstance, ProviderType
from faden_gateway.services.extensions import registry
from faden_gateway.services.gateway import governance as gov
from faden_gateway.services.gateway import provider_address, tool_classes
from faden_gateway.services.gateway.lease import LeaseManager
from faden_gateway.services.gateway.llm_adapter import CompletionResult, LLMAdapter
from faden_gateway.services.gateway.pii_client import PIIClient, SanitizeResult
from faden_gateway.services.gateway.routing import RouterService
from faden_gateway.services.gateway.service import _BACKGROUND, GatewayService
from faden_gateway.services.gateway.skills_client import SkillResolveResult, SkillsClient
from faden_gateway.services.registry import service_registry
from faden_gateway.settings import settings
from tests.test_gateway_pipeline_combined import (
    ALIAS,
    _chunk,
    _install_pii,
    _Observability,
    _pii,
    _seed,
    _session,
    _token,
)


@pytest.fixture(autouse=True)
def _modules_off_after() -> Any:
    yield
    service_registry.configure("pii", enabled=False, url=None)
    service_registry.configure("skills", enabled=False, url=None)


def _answer() -> CompletionResult:
    return CompletionResult(status_code=200, payload={
        "id": "c", "object": "chat.completion", "model": ALIAS,
        "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
    })


async def _model(self: LLMAdapter, **kwargs: Any) -> Any:
    if kwargs.get("stream"):
        async def pieces() -> Any:
            yield _chunk("ok")
            yield b"data: [DONE]\n\n"
        return pieces()
    return _answer()


def _client(app: FastAPI, timeout: float = 5.0) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test", timeout=timeout)


def _watch_scan_and_slot(
    monkeypatch: pytest.MonkeyPatch, db_session: AsyncSession, open_at: dict[str, list[bool]],
) -> None:
    fake = _install_pii(monkeypatch)
    lease = RouterService.pick_and_lease

    async def scan(self: PIIClient, **kw: Any) -> SanitizeResult:
        open_at.setdefault("scan", []).append(db_session.in_transaction())
        return await fake.sanitize(self, **kw)

    async def slot(self: RouterService, **kw: Any) -> Any:
        open_at.setdefault("slot", []).append(db_session.in_transaction())
        return await lease(self, **kw)

    monkeypatch.setattr(PIIClient, "sanitize", scan)
    monkeypatch.setattr(RouterService, "pick_and_lease", slot)
    monkeypatch.setattr(LLMAdapter, "completion", _model)


@pytest.mark.anyio
@pytest.mark.parametrize("stream", [False, True], ids=["whole", "streamed"])
async def test_the_pii_scan_and_the_slot_wait_hold_no_transaction(
    stream: bool, fastapi_app: FastAPI, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _seed(db_session, provider=ProviderType.VLLM, pii=_pii("tokenize_reversible"))
    fastapi_app.state.gateway_observability = _Observability()
    sid = await _session(db_session)
    open_at: dict[str, list[bool]] = {}
    _watch_scan_and_slot(monkeypatch, db_session, open_at)
    async with _client(fastapi_app) as c:
        r = await c.post("/v1/chat/completions", headers={"Authorization": f"Bearer {_token()}"}, json={
            "model": ALIAS, "stream": stream, "session_id": str(sid),
            "messages": [{"role": "user", "content": "I am Alice"}],
        })
    assert r.status_code == 200
    assert open_at == {"scan": [False], "slot": [False]}


class _WatchingCheck:
    """An input check, as a module would install one: it notes whether the request is in a transaction."""

    name = "watching_check"
    stages = frozenset({gov.GovernanceStage.INPUT})
    output_window_chars = 0

    def __init__(self, db_session: AsyncSession, open_at: dict[str, list[bool]]) -> None:
        self.db_session = db_session
        self.open_at = open_at

    async def check(self, ctx: gov.GovernanceContext) -> gov.GovernanceDecision | None:
        self.open_at.setdefault("check", []).append(self.db_session.in_transaction())
        return None


@pytest.mark.anyio
@pytest.mark.parametrize("with_check", [True, False], ids=["with-a-check", "without-checks"])
async def test_the_waits_on_other_services_before_the_slot_hold_no_transaction(
    with_check: bool, fastapi_app: FastAPI, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A chat without a session. Without checks, the tool rules are the last read before the skills lookup."""
    await _seed(db_session, provider=ProviderType.VLLM, pii=_pii("tokenize_reversible"))
    fastapi_app.state.gateway_observability = _Observability()
    open_at: dict[str, list[bool]] = {}
    _watch_scan_and_slot(monkeypatch, db_session, open_at)

    async def resolve(host: str) -> list[str]:
        open_at.setdefault("names", []).append(db_session.in_transaction())
        return []

    async def skills(self: SkillsClient, **_: Any) -> SkillResolveResult:
        # Beside the session step, which gives the connection back as it ends: a second to see that.
        for _ in range(50):
            if not db_session.in_transaction():
                break
            await asyncio.sleep(0.02)
        open_at.setdefault("skills", []).append(db_session.in_transaction())
        return SkillResolveResult()

    async def record(self: SkillsClient, **_: Any) -> None: ...

    monkeypatch.setattr(provider_address, "resolve", resolve)
    provider_address.forget()
    if with_check:
        monkeypatch.setattr(registry, "governance_checks", [
            *registry.governance_checks, _WatchingCheck(db_session, open_at),
        ])
    service_registry.configure("skills", enabled=True, url="http://skills.local")
    monkeypatch.setattr(settings, "skills_service_token", "t")
    monkeypatch.setattr(SkillsClient, "resolve_skills", skills)
    monkeypatch.setattr(SkillsClient, "record_usage", record)
    async with _client(fastapi_app) as c:
        r = await c.post("/v1/chat/completions", headers={"Authorization": f"Bearer {_token()}"}, json={
            "model": ALIAS, "messages": [{"role": "user", "content": "I am Alice"}],
        })
    assert r.status_code == 200, r.text
    assert set(open_at) == {"names", "skills", "scan", "slot"} | ({"check"} if with_check else set()), open_at
    assert not any(any(seen) for seen in open_at.values()), open_at


@pytest.mark.anyio
async def test_the_session_step_gives_its_connection_back_while_the_other_lookups_run(
    fastapi_app: FastAPI, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A chat id that is not the user's: the session step reads, stores nothing and still commits."""
    await _seed(db_session, provider=ProviderType.VLLM, pii=None)
    fastapi_app.state.gateway_observability = _Observability()
    monkeypatch.setattr(LLMAdapter, "completion", _model)
    looked_up = asyncio.Event()
    inject = GatewayService._inject_session_context  # noqa: SLF001

    async def session_step(self: GatewayService, *args: Any, **kwargs: Any) -> Any:
        try:
            return await inject(self, *args, **kwargs)
        finally:
            looked_up.set()

    seen: list[bool] = []

    async def skills(self: SkillsClient, **_: Any) -> SkillResolveResult:
        # Still running when the session step is done; given a second to see the transaction end.
        await asyncio.wait_for(looked_up.wait(), 2)
        for _ in range(50):
            if not db_session.in_transaction():
                break
            await asyncio.sleep(0.02)
        seen.append(db_session.in_transaction())
        return SkillResolveResult()

    async def record(self: SkillsClient, **_: Any) -> None: ...

    monkeypatch.setattr(GatewayService, "_inject_session_context", session_step)
    service_registry.configure("skills", enabled=True, url="http://skills.local")
    monkeypatch.setattr(settings, "skills_service_token", "t")
    monkeypatch.setattr(SkillsClient, "resolve_skills", skills)
    monkeypatch.setattr(SkillsClient, "record_usage", record)
    async with _client(fastapi_app) as c:
        r = await c.post("/v1/chat/completions", headers={"Authorization": f"Bearer {_token()}"}, json={
            "model": ALIAS, "session_id": str(uuid.uuid4()), "messages": [{"role": "user", "content": "hi"}],
        })
    assert r.status_code == 200, r.text
    assert looked_up.is_set()
    assert seen == [False]


@pytest.mark.anyio
@pytest.mark.parametrize("stream", [False, True], ids=["whole", "streamed"])
async def test_requests_waiting_for_a_slot_leave_the_pool_to_the_others(
    stream: bool, fastapi_app: FastAPI, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Three requests for a model with one slot, on a pool of one connection that waits 2 s at most.

    The first holds the slot until both others wait for it. All three are answered and logged.
    """
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'gateway.db'}",
        poolclass=AsyncAdaptedQueuePool, pool_size=1, max_overflow=0, pool_timeout=2,
    )
    async with engine.begin() as conn:
        await conn.run_sync(meta.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with sessions() as s:
        instance_id = await _seed(s, provider=ProviderType.VLLM, pii=None)
        one_slot = update(LLMProviderInstance).where(LLMProviderInstance.id == instance_id)
        await s.execute(one_slot.values(max_concurrency=1))
        await s.commit()
    fastapi_app.dependency_overrides.pop(get_db_session)
    fastapi_app.state.db_session_factory = sessions
    fastapi_app.state.gateway_observability = _Observability()
    monkeypatch.setattr(settings, "capacity_wait_sec", 10.0)
    # Each request reads the tool classes, as on a worker whose 30 s copy ran out: a read after the
    # side-by-side lookups and before the slot wait.
    monkeypatch.setattr(tool_classes.class_rules, "ttl_sec", 0.0)
    tool_classes.class_rules.invalidate()

    waiting: set[str] = set()
    two_wait = asyncio.Event()
    tried = LeaseManager.take_turn

    async def try_and_count(self: LeaseManager, **kw: Any) -> int | None:
        taken = await tried(self, **kw)
        if taken is None and kw["round_"] is not None:
            waiting.add(kw["request_id"])
            if len(waiting) >= 2:
                two_wait.set()
        return taken

    async def model(self: LLMAdapter, **kwargs: Any) -> Any:
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(two_wait.wait(), 4)
        return await _model(self, **kwargs)

    monkeypatch.setattr(LeaseManager, "take_turn", try_and_count)
    monkeypatch.setattr(LLMAdapter, "completion", model)
    earlier = set(_BACKGROUND)
    try:
        async with _client(fastapi_app, timeout=30.0) as c:
            answers = await asyncio.gather(*(
                c.post("/v1/chat/completions", headers={
                    "Authorization": f"Bearer {_token()}", "X-Request-Id": str(uuid.uuid4()),
                }, json={"model": ALIAS, "stream": stream, "messages": [{"role": "user", "content": "hi"}]})
                for _ in range(3)
            ))
        ours = set(_BACKGROUND) - earlier
        if ours:
            await asyncio.wait(ours, timeout=10)
        async with sessions() as s:
            logged = await s.scalar(select(func.count()).select_from(LLMGatewayRequestLog))
    finally:
        await engine.dispose()
    assert [r.status_code for r in answers] == [200, 200, 200], [r.text for r in answers]
    if stream:
        assert all("data: [DONE]" in r.text for r in answers), [r.text for r in answers]
    assert two_wait.is_set(), "two requests waited for the slot"
    assert logged == 3, "each request saved its log row"
