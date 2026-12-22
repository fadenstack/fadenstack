"""One prompt cache per person, or per team, on the gateway's own engines (cache_salt.py).

vLLM reuses the cached start of an earlier request only for a request with the same ``cache_salt``. These
tests hold the salt to what vLLM 0.31.0 takes, keep people (and teams) apart, and check that it reaches the
engine on both paths -- straight to vLLM and through LiteLLM -- and nowhere else.
"""

from __future__ import annotations

import hashlib
import json
import re

import httpx
import jwt
import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from faden_gateway.db.models.gateway import ProviderType
from faden_gateway.services.gateway import cache_salt
from faden_gateway.services.gateway.llm_adapter import LLMAdapter
from faden_gateway.services.gateway.usage_group import UsageGroupResolver
from faden_gateway.settings import settings
from tests.test_gateway_pipeline_combined import ALIAS, TEST_JWT_SECRET, _seed
from tests.test_llm_adapter_direct import USAGE, _engine, _event, _litellm_answers, _stream

DONE = b"data: [DONE]\n\n"


def _salt(user: str, *, tenant: str = "tenant-a", group: str | None = None, scope: str = "person") -> str:
    return cache_salt.salt(tenant_id=tenant, user_id=user, group_id=group, scope=scope)


# ── The salt ────────────────────────────────────────────────────────


def test_the_salt_is_one_vllm_takes() -> None:
    """The engine (vLLM 0.31.0) refuses a salt over 128 characters, or with @, /, backslash or NUL."""
    salt = _salt("user-1")
    assert re.fullmatch(r"[0-9a-f]{64}", salt)


def test_each_person_has_their_own_cache() -> None:
    assert _salt("user-1") == _salt("user-1")
    assert _salt("user-1") != _salt("user-2")
    # The same id in another tenant is another person.
    assert _salt("user-1") != _salt("user-1", tenant="tenant-b")
    # A team does not join people while the scope is the person.
    assert _salt("user-1", group="team-x") == _salt("user-1")


def test_a_team_shares_one_cache_when_the_scope_is_the_team() -> None:
    assert _salt("user-1", group="team-x", scope="team") == _salt("user-2", group="team-x", scope="team")
    assert _salt("user-1", group="team-x", scope="team") != _salt("user-1", group="team-y", scope="team")
    assert _salt("user-1", group="team-x", scope="team") != _salt("user-1", group="team-x", tenant="t-b", scope="team")
    # A team's cache is not any one person's.
    assert _salt("user-1", group="team-x", scope="team") != _salt("user-1")


def test_without_a_team_the_team_scope_keeps_each_person_apart() -> None:
    """No team, or one that could not be looked up (None): the person's own cache, never a shared one."""
    assert _salt("user-1", scope="team") == _salt("user-1")
    assert _salt("user-1", scope="team") != _salt("user-2", scope="team")


def test_the_scope_comes_from_the_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "prompt_cache_scope", "team")
    joined = cache_salt.salt(tenant_id="tenant-a", user_id="user-1", group_id="team-x")
    assert joined == cache_salt.salt(tenant_id="tenant-a", user_id="user-2", group_id="team-x")


def test_nobody_can_work_a_salt_out_from_the_ids(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keyed on the settings master key: not a plain hash of the ids, and another key gives another salt."""
    salt = _salt("user-1")
    for plain in ("person\x00tenant-a\x00user-1", "tenant-a:user-1", "user-1"):
        assert salt != hashlib.sha256(plain.encode()).hexdigest()
    monkeypatch.setattr(settings, "settings_master_key", "another master key")
    assert _salt("user-1") != salt


def test_the_setting_takes_only_person_or_team() -> None:
    from pydantic import ValidationError  # noqa: PLC0415

    from faden_gateway.settings import Settings  # noqa: PLC0415

    with pytest.raises(ValidationError):
        Settings(prompt_cache_scope="shared")  # type: ignore[arg-type]


# ── Where it goes ───────────────────────────────────────────────────


@pytest.mark.anyio
async def test_the_salt_reaches_vllm_on_the_direct_stream() -> None:
    seen: list[httpx.Request] = []
    async with _engine([_event({"content": "ok"}), DONE], seen) as http:
        await _stream(LLMAdapter(http_client=http), cache_salt="a" * 64)
    assert json.loads(seen[0].content)["cache_salt"] == "a" * 64


@pytest.mark.anyio
async def test_the_salt_reaches_vllm_through_litellm_as_its_own_field(monkeypatch: pytest.MonkeyPatch) -> None:
    """LiteLLM drops a field it does not know: vLLM's own go as extra_body, the salt with them."""
    calls = _litellm_answers(monkeypatch)
    await _stream(LLMAdapter(), extra_params={"api_version": "2024-01"}, cache_salt="b" * 64)
    (call,) = calls
    assert call["extra_body"] == {"cache_salt": "b" * 64}
    assert "cache_salt" not in {k for k in call if k != "extra_body"}


@pytest.mark.anyio
async def test_the_gateways_salt_wins_over_an_instances_extra_parameter(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _litellm_answers(monkeypatch)
    await _stream(LLMAdapter(), extra_params={"cache_salt": "shared"}, cache_salt="c" * 64)
    assert calls[0]["extra_body"] == {"cache_salt": "c" * 64}


@pytest.mark.anyio
@pytest.mark.parametrize(
    "provider", [ProviderType.REMOTE_OPENAI, ProviderType.REMOTE_CUSTOM, ProviderType.OLLAMA, ProviderType.LLAMACPP],
)
async def test_no_other_server_is_sent_the_salt(provider: ProviderType, monkeypatch: pytest.MonkeyPatch) -> None:
    """Another server would refuse a field it does not know, or pass it on to a third party."""
    calls = _litellm_answers(monkeypatch)
    await _stream(LLMAdapter(), provider_type=provider, cache_salt="d" * 64)
    (call,) = calls
    assert "cache_salt" not in call and "cache_salt" not in (call.get("extra_body") or {})


@pytest.mark.anyio
async def test_a_clients_own_salt_never_reaches_the_engine() -> None:
    """A client cannot pick a cache: its cache_salt is not passed on, and the gateway's is sent instead."""
    seen: list[httpx.Request] = []
    async with _engine([DONE, DONE], seen) as http:
        adapter = LLMAdapter(http_client=http)
        payload = {"model": "qwen", "messages": [{"role": "user", "content": "hi"}], "cache_salt": "mine"}
        await _stream(adapter, payload=payload)
        await _stream(adapter, payload=payload, cache_salt="e" * 64)
    assert "cache_salt" not in json.loads(seen[0].content)
    assert json.loads(seen[1].content)["cache_salt"] == "e" * 64


# ── Through the gateway ─────────────────────────────────────────────


def _token_of(user: str) -> str:
    return jwt.encode({"sub": user, "tenant_id": "tenant-a"}, TEST_JWT_SECRET, algorithm="HS256")


async def _salts_sent(fastapi_app: FastAPI, client: AsyncClient, users: list[str]) -> list[str | None]:
    """The cache_salt the engine got for one chat of each of *users*, in order."""
    seen: list[httpx.Request] = []
    answer = [_event({"role": "assistant", "content": "ok"}), USAGE, DONE]
    for user in users:
        engine = _engine(answer, seen)
        fastapi_app.state.http_client = engine
        r = await client.post("/v1/chat/completions", headers={"Authorization": f"Bearer {_token_of(user)}"}, json={
            "model": ALIAS, "stream": True, "messages": [{"role": "user", "content": "The same long start"}],
        })
        await engine.aclose()
        assert r.status_code == 200, r.text
    return [json.loads(request.content).get("cache_salt") for request in seen]


@pytest.mark.anyio
async def test_each_persons_chat_reaches_the_engine_with_their_own_salt(
    fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession,
) -> None:
    await _seed(db_session, provider=ProviderType.VLLM, pii=None)
    first, again, other = await _salts_sent(fastapi_app, client, ["user-1", "user-1", "user-2"])
    assert first == again == _salt("user-1")
    assert other == _salt("user-2") != first


@pytest.mark.anyio
async def test_a_team_shares_its_salt_through_the_gateway(
    fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With the team scope, two members share a cache; a person whose team lookup fails keeps their own."""
    monkeypatch.setattr(settings, "prompt_cache_scope", "team")
    teams = {"user-1": "team-x", "user-2": "team-x"}

    async def team_of(user_id: str) -> str | None:
        if user_id == "user-3":
            raise OSError("backend database unreachable")
        return teams.get(user_id)

    fastapi_app.state.usage_group_resolver = UsageGroupResolver(team_of)
    await _seed(db_session, provider=ProviderType.VLLM, pii=None)
    one, two, three = await _salts_sent(fastapi_app, client, ["user-1", "user-2", "user-3"])
    assert one == two == _salt("user-1", group="team-x", scope="team")
    assert three == _salt("user-3") not in (one, two)
