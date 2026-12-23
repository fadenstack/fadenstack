"""The agent routes: ``/v1/agents/{agent}/...``.

An agent token works on its own agent only, and only there; access follows
the agent's grants; the agent's version shapes the request (instructions
first, its model, its host tool contract); the request runs through the same
pipeline as ``/v1/chat/completions`` with no server session, and answers in
the OpenAI shapes, streamed or whole. The request log names the agent, device
and conversation -- nothing of the conversation itself is kept.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import time
import uuid
from collections.abc import AsyncIterator, Iterator
from typing import Any

import httpx
import jwt
import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from faden_gateway.db.models.gateway import (
    AgentClientEvent,
    AgentClientManifest,
    ChatSession,
    LLMGatewayRequestLog,
    LLMPoolMembership,
    LLMProviderInstance,
    ProviderType,
    TenantLLMPolicy,
)
from faden_gateway.services.extensions import registry
from faden_gateway.services.gateway import agent_manifests
from faden_gateway.services.gateway.agents import (
    AgentDirectory,
    AgentLookupError,
    AgentProfile,
    AgentRequest,
    ApiTokenRecord,
    DeviceSignIn,
    TtlCache,
    UserFlags,
)
from faden_gateway.services.gateway.llm_adapter import CompletionResult, LLMAdapter
from faden_gateway.services.gateway.skills_client import ResolvedSkill, SkillResolveResult, SkillsClient
from faden_gateway.services.gateway.service import GatewayService, _agent_tools, _Prepared
from faden_gateway.services.gateway.usage_group import UsageGroupResolver
from faden_gateway.web.api.v1.agents import REASONING_LEVELS, apply_agent
from faden_gateway.services.registry import service_registry
from faden_gateway.settings import settings
from tests.test_gateway_pipeline_combined import (
    ALIAS,
    TEST_JWT_SECRET,
    _chunk,
    _install_pii,
    _Observability,
    _pii,
    _seed,
)

AGENT_ID = str(uuid.uuid4())
OTHER_AGENT_ID = str(uuid.uuid4())
USER = "11111111-1111-1111-1111-111111111111"
MAINTAINER = "22222222-2222-2222-2222-222222222222"
TEAM = "33333333-3333-3333-3333-333333333333"
INSTRUCTIONS = "You help with EPLAN pages. Answer briefly."
ANSWER = "Page 12 holds the motor circuit."
USAGE = {"prompt_tokens": 21, "completion_tokens": 7, "total_tokens": 28}
CHATS = frozenset({"chat.sessions:create", "chat.sessions:read"})


def _profile(**overrides: Any) -> AgentProfile:
    fields: dict[str, Any] = {
        "id": AGENT_ID,
        "tenant_id": "tenant-a",
        "slug": "eplan-assistant",
        "name": "EPLAN assistant",
        "status": "published",
        "published": True,
        "version": 3,
        "instructions": INSTRUCTIONS,
        "model_alias": ALIAS,
        "knowledge": (),
        "server_tools": None,
        "host_tool_contract": ({"name": "read_page", "risk": "read"},),
        "local_mcp_mode": "disable",
        "ui": {"greeting": "Hi"},
        "extensions": {},
        "maintainers": frozenset({MAINTAINER}),
        "grant_users": frozenset({USER}),
        "grant_groups": frozenset(),
        "instructions_sha256": "abc",
    }
    fields.update(overrides)
    return AgentProfile(**fields)


class _Backend:
    """The backend database, as the directory reads it."""

    def __init__(self) -> None:
        self.agents: dict[str, AgentProfile] = {}
        # Both chat (default_user): the plain chat route asks for it.
        self.users: dict[str, UserFlags] = {
            USER: UserFlags(is_active=True, is_superuser=False, chat_permissions=CHATS),
            MAINTAINER: UserFlags(is_active=True, is_superuser=False, chat_permissions=CHATS),
        }
        self.groups: dict[str, tuple[str, ...]] = {}
        self.agent_reads = 0
        self.user_reads = 0
        self.fail = False

    def put(self, profile: AgentProfile) -> None:
        self.agents[profile.slug] = self.agents[profile.id] = profile

    async def agent(self, key: tuple[str, str]) -> AgentProfile | None:
        self.agent_reads += 1
        if self.fail:
            raise AgentLookupError("backend database down")
        profile = self.agents.get(key[1])
        return profile if profile is not None and profile.tenant_id == key[0] else None

    async def user(self, user_id: str) -> UserFlags | None:
        self.user_reads += 1
        return self.users.get(user_id)

    async def save_language(self, user_id: str, language: str | None) -> None:
        if self.fail:
            raise AgentLookupError("backend database down")
        self.users[user_id] = dataclasses.replace(self.users[user_id], language=language)

    async def user_language(self, user_id: str) -> str | None:
        user = self.users.get(user_id)
        return user.language if user is not None else None

    async def memberships(self, user_id: str) -> tuple[str, ...]:
        return self.groups.get(user_id, ())


@pytest.fixture
def backend(fastapi_app: FastAPI) -> _Backend:
    fake = _Backend()
    fake.put(_profile())
    fastapi_app.state.agent_directory = AgentDirectory(
        fetch_agent=fake.agent, fetch_user=fake.user, save_language=fake.save_language,
    )
    fastapi_app.state.group_membership_resolver = UsageGroupResolver(fake.memberships, ttl_sec=60.0)
    fastapi_app.state.gateway_observability = _Observability()
    return fake


@pytest.fixture
def clean_registry() -> Iterator[None]:
    saved = (list(registry.agent_access_rules), set(registry.agent_extensions), list(registry.required_client_modules))
    yield
    registry.agent_access_rules[:] = saved[0]
    registry.agent_extensions.clear()
    registry.agent_extensions.update(saved[1])
    registry.required_client_modules[:] = saved[2]


def _agent_token(agent_id: str = AGENT_ID, *, sub: str = USER, **extra: Any) -> str:
    now = int(time.time())
    claims = {
        "sub": sub, "tenant_id": "tenant-a", "aud": f"agent:{agent_id}", "typ": "agent",
        "did": "device-7", "dev": False, "iat": now, "exp": now + 600, **extra,
    }
    return jwt.encode(claims, TEST_JWT_SECRET, algorithm="HS256")


def _login_token(sub: str) -> str:
    return jwt.encode({"sub": sub, "tenant_id": "tenant-a"}, TEST_JWT_SECRET, algorithm="HS256")


def _headers(token: str | None = None, **extra: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token or _agent_token()}", **extra}


def _model(monkeypatch: pytest.MonkeyPatch, sent: list[dict[str, Any]], *, fail_after: int | None = None) -> None:
    """The model answers ANSWER in pieces, with usage last, and keeps what it was sent."""

    async def completion(self: LLMAdapter, **kwargs: Any) -> Any:
        sent.append(kwargs["payload"])
        if kwargs.get("stream"):
            async def pieces() -> AsyncIterator[bytes]:
                for n, i in enumerate(range(0, len(ANSWER), 4)):
                    if fail_after is not None and n == fail_after:
                        raise ConnectionError("upstream reset")
                    yield _chunk(ANSWER[i:i + 4])
                done = {"id": "c", "object": "chat.completion.chunk", "model": ALIAS,
                        "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}
                yield f"data: {json.dumps(done)}\n\n".encode()
                usage = {"id": "c", "object": "chat.completion.chunk", "model": ALIAS, "choices": [], "usage": USAGE}
                yield f"data: {json.dumps(usage)}\n\n".encode()
                yield b"data: [DONE]\n\n"
            return pieces()
        return CompletionResult(status_code=200, payload={
            "id": "chatcmpl-1", "object": "chat.completion", "created": 1, "model": ALIAS,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": ANSWER}, "finish_reason": "stop"}],
            "usage": USAGE,
        })

    monkeypatch.setattr(LLMAdapter, "completion", completion)


def _events(sse: str) -> list[Any]:
    """The data lines of an SSE body, decoded; ``[DONE]`` as the string."""
    out: list[Any] = []
    for line in sse.splitlines():
        if line.startswith("data: "):
            data = line[6:]
            out.append(data if data == "[DONE]" else json.loads(data))
    return out


def _text(events: list[Any]) -> str:
    return "".join(
        (choice.get("delta") or {}).get("content") or ""
        for event in events if isinstance(event, dict)
        for choice in event.get("choices", [])
    )


def _logged_stream(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []

    async def log(self: GatewayService, **fields: Any) -> None:
        rows.append(fields)

    monkeypatch.setattr(GatewayService, "_audit_on_own_session", log)
    return rows


async def _until(condition: Any, seconds: float = 2.0) -> None:
    for _ in range(int(seconds / 0.01)):
        if condition():
            return
        await asyncio.sleep(0.01)


def _chat(**body: Any) -> dict[str, Any]:
    return {"model": "whatever-the-client-says", "messages": [{"role": "user", "content": "What is on page 12?"}], **body}


URL = "/v1/agents/eplan-assistant/chat/completions"


# -- the answer ---------------------------------------------------------------------


@pytest.mark.anyio
async def test_a_whole_answer_is_an_openai_completion_with_usage(
    client: AsyncClient, db_session: AsyncSession, backend: _Backend, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _seed(db_session, provider=ProviderType.REMOTE_OPENAI, pii=None)
    sent: list[dict[str, Any]] = []
    _model(monkeypatch, sent)

    r = await client.post(URL, headers=_headers(**{"X-Faden-Conversation-Id": "conv-1", "X-Faden-Turn-Id": "t-4"}),
                          json=_chat())
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["object"] == "chat.completion"
    assert body["choices"][0]["message"] == {"role": "assistant", "content": ANSWER}
    assert body["choices"][0]["finish_reason"] == "stop"
    assert body["usage"] == USAGE
    assert r.headers["x-request-id"]

    upstream = sent[0]
    assert upstream["model"] == ALIAS, "the agent's model, not the client's"
    contents = [m["content"] for m in upstream["messages"]]
    assert INSTRUCTIONS in contents, "the agent's instructions reach the model"
    assert contents.index(INSTRUCTIONS) < contents.index("What is on page 12?"), "before the conversation"
    assert "session_id" not in upstream

    row = (await db_session.execute(select(LLMGatewayRequestLog))).scalar_one()
    assert (row.agent_id, row.device_id, row.conversation_id, row.turn_id) == (AGENT_ID, "device-7", "conv-1", "t-4")
    assert (row.prompt_tokens, row.completion_tokens, row.total_tokens) == (21, 7, 28)
    assert row.session_id is None
    assert (await db_session.execute(select(ChatSession))).first() is None, "no server session"


@pytest.mark.anyio
async def test_a_streamed_answer_arrives_whole_with_usage_and_done(
    client: AsyncClient, db_session: AsyncSession, backend: _Backend, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _seed(db_session, provider=ProviderType.REMOTE_OPENAI, pii=None)
    _model(monkeypatch, [])
    logged = _logged_stream(monkeypatch)

    r = await client.post(URL, headers=_headers(**{"X-Faden-Conversation-Id": "conv-2"}), json=_chat(stream=True))
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/event-stream")
    events = _events(r.text)
    assert _text(events) == ANSWER, "not a character lost"
    assert events[-1] == "[DONE]" and events.count("[DONE]") == 1
    chunks = [e for e in events if isinstance(e, dict)]
    assert all(e["object"] == "chat.completion.chunk" for e in chunks)
    assert chunks[-1]["usage"] == USAGE, "usage in the last chunk, as OpenAI sends it"
    assert not any("error" in e for e in chunks)

    await _until(lambda: logged)
    assert logged[0]["agent_id"] == AGENT_ID and logged[0]["conversation_id"] == "conv-2"
    assert logged[0]["total_tokens"] == 28
    assert logged[0]["status_code"] == 200


@pytest.mark.anyio
async def test_a_stream_that_breaks_says_so_before_done(
    client: AsyncClient, db_session: AsyncSession, backend: _Backend, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _seed(db_session, provider=ProviderType.REMOTE_OPENAI, pii=None)
    _model(monkeypatch, [], fail_after=2)
    logged = _logged_stream(monkeypatch)

    for url, token in ((URL, _agent_token()), ("/v1/chat/completions", _login_token(USER))):
        r = await client.post(url, headers=_headers(token), json=_chat(model=ALIAS, stream=True))
        events = _events(r.text)
        assert _text(events) == ANSWER[:8], "what came before the break still arrives"
        assert events[-2]["error"]["code"] == "upstream_stream_failed", "the break is said, not hidden"
        assert events[-1] == "[DONE]"
    await _until(lambda: len(logged) == 2)
    assert {row["status_code"] for row in logged} == {502}


@pytest.mark.anyio
async def test_a_skill_assigned_to_an_agent_reaches_that_agent_only(
    client: AsyncClient, fastapi_app: FastAPI, db_session: AsyncSession, backend: _Backend,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """C-1 (sdk/51 F01): the agent and its version go to skill resolution, so an ``assistant`` assignment matches.

    The fake service matches as ``faden_skills.services.resolve`` does: an assignment with the target ``assistant``
    applies only when the request names that agent's id.
    """
    await _seed(db_session, provider=ProviderType.REMOTE_OPENAI, pii=None)
    backend.put(_profile(id=OTHER_AGENT_ID, slug="tia-assistant", version=5))
    service_registry.configure("skills", enabled=True, url="http://skills.local")
    monkeypatch.setattr(settings, "skills_service_token", "skills-token")
    asked: list[dict[str, Any]] = []

    async def resolve(self: Any, **kwargs: Any) -> SkillResolveResult:
        asked.append(kwargs)
        if kwargs.get("assistant_id") != AGENT_ID:
            return SkillResolveResult()
        return SkillResolveResult(skills=[ResolvedSkill(
            skill_id="s-eplan", name="EPLAN pages", slug="eplan-pages", version=1,
            body_markdown="Name pages by their sheet number.", priority=50, score=150, matched_by="assignment",
        )])

    async def record(self: Any, **_: Any) -> None: ...

    monkeypatch.setattr(SkillsClient, "resolve_skills", resolve)
    monkeypatch.setattr(SkillsClient, "record_usage", record)
    sent: list[dict[str, Any]] = []
    _model(monkeypatch, sent)
    try:
        r = await client.post(URL, headers=_headers(), json=_chat())
        assert r.status_code == 200, r.text
        r = await client.post(
            "/v1/agents/tia-assistant/chat/completions", headers=_headers(_agent_token(OTHER_AGENT_ID)), json=_chat(),
        )
        assert r.status_code == 200, r.text
        r = await client.post("/v1/chat/completions", headers=_headers(_login_token(USER)), json=_chat(model=ALIAS))
        assert r.status_code == 200, r.text
    finally:
        service_registry.configure("skills", enabled=False, url=None)

    assert [(a.get("assistant_id"), a.get("assistant_version")) for a in asked] == [
        (AGENT_ID, 3), (OTHER_AGENT_ID, 5), (None, None),
    ], "each agent names itself and its version; a plain chat names none"
    skill = "Name pages by their sheet number."
    on_agent, on_other, plain = (json.dumps(payload["messages"]) for payload in sent)
    assert skill in on_agent
    assert skill not in on_other, "another agent does not get it"
    assert skill not in plain, "a plain chat does not get it"


@pytest.mark.anyio
async def test_the_skills_client_sends_the_agent_and_its_version_to_resolution() -> None:
    """What reaches ``POST /api/internal/skills/resolve`` (the skills service matches ``assistant_id``)."""
    bodies: list[dict[str, Any]] = []

    def answer(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json={"skills": []})

    async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as http:
        skills = SkillsClient(base_url="http://skills.local", http_client=http, service_token="t")
        await skills.resolve_skills(tenant_id="tenant-a", user_id=USER, assistant_id=AGENT_ID, assistant_version=3)
        await skills.resolve_skills(tenant_id="tenant-a", user_id=USER)
    assert [(b["assistant_id"], b["assistant_version"]) for b in bodies] == [(AGENT_ID, 3), (None, None)]


@pytest.mark.anyio
async def test_the_agent_endpoint_keeps_no_session(
    client: AsyncClient, db_session: AsyncSession, backend: _Backend, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _seed(db_session, provider=ProviderType.REMOTE_OPENAI, pii=None)
    _model(monkeypatch, [])
    r = await client.post(URL, headers=_headers(), json=_chat(session_id=str(uuid.uuid4())))
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "session_not_supported"


# -- tokens and access ---------------------------------------------------------------------


@pytest.mark.anyio
async def test_a_token_for_another_agent_is_refused(client: AsyncClient, backend: _Backend) -> None:
    backend.put(_profile(id=OTHER_AGENT_ID, slug="tia-assistant"))
    r = await client.post(URL, headers=_headers(_agent_token(OTHER_AGENT_ID)), json=_chat())
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "agent_mismatch"


@pytest.mark.anyio
async def test_an_agent_token_is_refused_on_the_plain_routes(client: AsyncClient, backend: _Backend) -> None:
    for method, url in (("post", "/v1/chat/completions"), ("get", "/v1/models")):
        r = await client.request(method, url, headers=_headers(), json=_chat() if method == "post" else None)
        assert r.status_code == 403, url
        assert r.json()["error"]["code"] == "agent_token_not_allowed"


@pytest.mark.anyio
async def test_other_tokens_work_for_maintainers_only(
    client: AsyncClient, db_session: AsyncSession, backend: _Backend, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _seed(db_session, provider=ProviderType.REMOTE_OPENAI, pii=None)
    _model(monkeypatch, [])
    r = await client.post(URL, headers=_headers(_login_token(USER)), json=_chat())
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "agent_token_required"
    r = await client.post(URL, headers=_headers(_login_token(MAINTAINER)), json=_chat())
    assert r.status_code == 200, r.text


@pytest.mark.anyio
async def test_access_follows_grants_and_the_agents_state(
    client: AsyncClient, db_session: AsyncSession, backend: _Backend, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _seed(db_session, provider=ProviderType.REMOTE_OPENAI, pii=None)
    _model(monkeypatch, [])
    cases = [
        (_profile(grant_users=frozenset()), 403, "agent_not_granted"),
        (_profile(grant_users=frozenset(), grant_groups=frozenset({TEAM})), 200, None),
        (_profile(status="retired"), 403, "agent_retired"),
        (_profile(status="draft", published=False), 403, "agent_not_published"),
        (_profile(extensions={"pii": {"mode": "device_only"}}), 403, "agent_needs_enterprise"),
        # A restriction on the agent itself (Enterprise's exclusions) that nothing enforces now.
        (_profile(restricted_by=("exclusions",)), 403, "agent_needs_enterprise"),
    ]
    backend.groups[USER] = (TEAM,)
    for profile, code, error in cases:
        backend.put(profile)
        client_app = client._transport.app  # type: ignore[attr-defined]  # noqa: SLF001
        client_app.state.agent_directory.invalidate()
        r = await client.post(URL, headers=_headers(), json=_chat())
        assert r.status_code == code, (profile, r.text)
        if error:
            assert r.json()["error"]["code"] == error


@pytest.mark.anyio
async def test_a_deactivated_user_is_refused(client: AsyncClient, backend: _Backend) -> None:
    backend.users[USER] = UserFlags(is_active=False, is_superuser=False)
    r = await client.post(URL, headers=_headers(), json=_chat())
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "user_inactive"


@pytest.mark.anyio
async def test_a_signed_out_device_is_refused_at_once(
    fastapi_app: FastAPI, client: AsyncClient, backend: _Backend,
) -> None:
    """Signing a device out ends the access token it holds now, not when it expires (ASVS 5.0 V7.4.1)."""
    rows: dict[str, DeviceSignIn] = {"device-7": DeviceSignIn(USER, AGENT_ID, revoked=False)}
    down = False

    async def fetch_device_sign_in(device_id: str) -> DeviceSignIn | None:
        if down:
            raise AgentLookupError("database down")
        return rows.get(device_id)

    fastapi_app.state.agent_directory = AgentDirectory(
        fetch_agent=backend.agent, fetch_user=backend.user, fetch_device_sign_in=fetch_device_sign_in,
    )
    profile = "/v1/agents/eplan-assistant/profile"
    r = await client.get(profile, headers=_headers())
    assert r.status_code == 200, r.text

    for case, row in (
        ("signed out", DeviceSignIn(USER, AGENT_ID, revoked=True)),
        ("someone else's device", DeviceSignIn(MAINTAINER, AGENT_ID, revoked=False)),
        ("a sign-in to another agent", DeviceSignIn(USER, OTHER_AGENT_ID, revoked=False)),
        ("no such sign-in", None),
    ):
        rows.pop("device-7", None)
        if row is not None:
            rows["device-7"] = row
        for r in (
            await client.get(profile, headers=_headers()),
            await client.post(URL, headers=_headers(), json=_chat()),
        ):
            assert r.status_code == 401, (case, r.text)
            assert r.json()["error"]["code"] == "sign_in_ended", case

    rows["device-7"] = DeviceSignIn(USER, AGENT_ID, revoked=False)
    r = await client.get(profile, headers=_headers(_agent_token(did="")))
    assert (r.status_code, r.json()["error"]["code"]) == (401, "sign_in_ended"), "a token that names no device"
    down = True
    r = await client.get(profile, headers=_headers())
    assert (r.status_code, r.json()["error"]["code"]) == (503, "agent_lookup_failed"), "unreadable: refused"


def _api_token(sub: str, jti: str) -> str:
    now = int(time.time())
    claims = {"sub": sub, "tenant_id": "tenant-a", "typ": "api", "jti": jti, "iat": now, "exp": now + 600}
    return jwt.encode(claims, TEST_JWT_SECRET, algorithm="HS256")


@pytest.mark.anyio
async def test_a_revoked_or_expired_api_token_is_refused_here_too(
    fastapi_app: FastAPI, client: AsyncClient, backend: _Backend,
) -> None:
    """A maintainer's API token is checked against its row as on the plain routes."""
    rows = {
        "live": ApiTokenRecord(MAINTAINER, revoked=False, tenant_id="tenant-a"),
        "revoked": ApiTokenRecord(MAINTAINER, revoked=True, tenant_id="tenant-a"),
        "expired": ApiTokenRecord(MAINTAINER, revoked=False, expired=True, tenant_id="tenant-a"),
    }
    ids = {name: str(uuid.uuid4()) for name in rows}

    async def fetch_api_token(token_id: str) -> ApiTokenRecord | None:
        return next((rows[name] for name, jti in ids.items() if jti == token_id), None)

    fastapi_app.state.agent_directory = AgentDirectory(
        fetch_agent=backend.agent, fetch_user=backend.user, fetch_api_token=fetch_api_token,
    )
    for path in ("/v1/agents/eplan-assistant/profile", "/v1/agents/eplan-assistant/models"):
        for name, code in (("revoked", "api_token_revoked"), ("expired", "api_token_expired")):
            r = await client.get(path, headers=_headers(_api_token(MAINTAINER, ids[name])))
            assert r.status_code == 401, (path, name, r.text)
            assert r.json()["error"]["code"] == code
        r = await client.get(path, headers=_headers(_api_token(MAINTAINER, str(uuid.uuid4()))))
        assert (r.status_code, r.json()["error"]["code"]) == (401, "api_token_revoked"), "a token with no row"
        r = await client.get(path, headers=_headers(_api_token(MAINTAINER, ids["live"])))
        assert r.status_code == 200, (path, r.text)


@pytest.mark.anyio
async def test_an_api_tokens_tenant_is_its_rows_not_its_claims(
    fastapi_app: FastAPI, client: AsyncClient, backend: _Backend,
) -> None:
    """The claim names the agent's tenant, the row another: the row decides."""
    jti = str(uuid.uuid4())

    async def fetch_api_token(token_id: str) -> ApiTokenRecord | None:
        return ApiTokenRecord(MAINTAINER, revoked=False, tenant_id="default") if token_id == jti else None

    fastapi_app.state.agent_directory = AgentDirectory(
        fetch_agent=backend.agent, fetch_user=backend.user, fetch_api_token=fetch_api_token,
    )
    r = await client.get("/v1/agents/eplan-assistant/profile", headers=_headers(_api_token(MAINTAINER, jti)))
    assert (r.status_code, r.json()["error"]["code"]) == (404, "agent_not_found")


@pytest.mark.anyio
async def test_enterprise_rules_and_extensions_plug_in(
    client: AsyncClient, db_session: AsyncSession, backend: _Backend, monkeypatch: pytest.MonkeyPatch,
    clean_registry: None,
) -> None:
    await _seed(db_session, provider=ProviderType.REMOTE_OPENAI, pii=None)
    _model(monkeypatch, [])
    backend.put(_profile(extensions={"pii": {"mode": "device_only"}}))
    registry.agent_extensions.add("pii")
    registry.required_client_modules.append(
        lambda ext: ["pii.local"] if ext.get("pii", {}).get("mode") == "device_only" else [],
    )
    r = await client.get("/v1/agents/eplan-assistant/profile", headers=_headers())
    assert r.status_code == 200
    assert r.json()["required_client_modules"] == ["pii.local"]

    async def exclude(user_id: str, agent_id: str) -> str | None:
        return "Excluded from this agent." if user_id == USER else None

    registry.agent_access_rules.append(exclude)
    r = await client.post(URL, headers=_headers(), json=_chat())
    assert r.status_code == 403
    assert r.json()["error"] == {
        "message": "Excluded from this agent.", "type": "permission_error",
        "param": None, "code": "agent_access_denied",
    }


@pytest.mark.anyio
async def test_the_profile_says_whether_the_agents_model_sees_pictures(
    client: AsyncClient, db_session: AsyncSession, backend: _Backend,
) -> None:
    first = await _seed(db_session, provider=ProviderType.VLLM, pii=None)
    backend.put(_profile())

    async def vision() -> Any:
        r = await client.get("/v1/agents/eplan-assistant/profile", headers=_headers())
        assert r.status_code == 200
        return r.json()["vision"]

    async def capabilities(instance_id: uuid.UUID, caps: dict[str, Any] | None) -> None:
        instance = await db_session.get(LLMProviderInstance, instance_id)
        assert instance is not None
        instance.capabilities = caps
        await db_session.commit()

    assert await vision() is None, "nobody said"
    await capabilities(first, {"vision": True, "tools": True})
    assert await vision() is True
    instance = await db_session.get(LLMProviderInstance, first)
    assert instance is not None
    instance.capabilities, instance.node_metadata = None, {"task": "chat", "vision": True}  # as the backend publishes it
    await db_session.commit()
    assert await vision() is True

    second = uuid.uuid4()
    db_session.add_all([
        LLMProviderInstance(id=second, type=ProviderType.VLLM, base_url="http://second.local", enabled=True),
        LLMPoolMembership(model_alias=ALIAS, provider_instance_id=second, enabled=True),
    ])
    await db_session.commit()
    assert await vision() is None, "one instance says nothing: a request may go there"
    await capabilities(second, {"vision": False})
    assert await vision() is False


@pytest.mark.anyio
async def test_the_profile_and_the_agents_model_list_say_the_models_context_length(
    client: AsyncClient, db_session: AsyncSession, backend: _Backend,
) -> None:
    """0.7.2 K: the SDK sizes its context to the agent's model, as the agent sees it."""
    first = await _seed(db_session, provider=ProviderType.VLLM, pii=None)
    backend.put(_profile())

    async def windows() -> tuple[Any, Any]:
        profile = await client.get("/v1/agents/eplan-assistant/profile", headers=_headers())
        models = await client.get("/v1/agents/eplan-assistant/models", headers=_headers())
        assert profile.status_code == 200 and models.status_code == 200
        [entry] = models.json()["data"]
        assert entry["id"] == profile.json()["model"]
        return profile.json()["context_length"], entry["context_length"]

    assert await windows() == (None, None), "nobody said"
    instance = await db_session.get(LLMProviderInstance, first)
    assert instance is not None
    instance.node_metadata = {"task": "chat", "context_length": 32768}  # as the backend publishes it
    await db_session.commit()
    assert await windows() == (32768, 32768)


@pytest.mark.anyio
@pytest.mark.parametrize(("task", "images"), [("images", True), ("chat", False)])
async def test_the_profile_says_whether_the_agents_tools_can_make_pictures(
    task: str, images: bool, client: AsyncClient, db_session: AsyncSession, backend: _Backend,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With image generation on, as a later version has it; 0.7.1 says no (test_image_generation_off)."""
    from faden_gateway.services.gateway import image_generation

    monkeypatch.setattr(image_generation, "ENABLED", True)
    await _seed(db_session, provider=ProviderType.VLLM, pii=None, node_metadata={"task": task})
    backend.put(_profile())
    r = await client.get("/v1/agents/eplan-assistant/profile", headers=_headers())
    assert r.status_code == 200
    assert r.json()["images"] is images


@pytest.mark.anyio
async def test_unknown_agents_and_a_lost_backend_are_told_apart(client: AsyncClient, backend: _Backend) -> None:
    r = await client.post("/v1/agents/nope/chat/completions", headers=_headers(), json=_chat())
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "agent_not_found"
    backend.fail = True
    r = await client.post("/v1/agents/other/chat/completions", headers=_headers(), json=_chat())
    assert r.status_code == 503
    assert r.json()["error"]["code"] == "agent_lookup_failed"


@pytest.mark.anyio
async def test_a_bad_conversation_id_is_refused(client: AsyncClient, backend: _Backend) -> None:
    r = await client.post(URL, headers=_headers(**{"X-Faden-Conversation-Id": "bad id!"}), json=_chat())
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "invalid_header"


# -- the PII mode a conversation asks for -------------------------------------------------


@pytest.fixture
def pii_service(monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    """The PII service, faked: it records the mode of each scan. Switched off again after the test."""
    yield _install_pii(monkeypatch)
    service_registry.configure("pii", enabled=False, url=None)


async def _tenant_switch(db_session: AsyncSession, on: bool) -> None:
    policy = await db_session.get(TenantLLMPolicy, "tenant-a")
    assert policy is not None
    policy.allow_mode_override = on
    await db_session.commit()


@pytest.mark.anyio
@pytest.mark.parametrize("tenant", [False, True], ids=["tenant-off", "tenant-on"])
@pytest.mark.parametrize("agent", [None, True, False], ids=["agent-follows", "agent-allows", "agent-refuses"])
async def test_the_agents_pii_setting_decides_over_the_tenants(
    tenant: bool, agent: bool | None,
    client: AsyncClient, db_session: AsyncSession, backend: _Backend, monkeypatch: pytest.MonkeyPatch,
    pii_service: Any,
) -> None:
    """The conversation asks for tokenize (``X-Faden-PII-Mode``); the floor redacts."""
    await _seed(db_session, provider=ProviderType.REMOTE_OPENAI, pii=_pii("redact"))
    await _tenant_switch(db_session, tenant)
    backend.put(_profile(pii_allow_mode_override=agent))
    fake = pii_service
    sent: list[dict[str, Any]] = []
    _model(monkeypatch, sent)

    chat = {**_chat(), "messages": [{"role": "user", "content": "I am Alice"}]}
    r = await client.post(URL, headers=_headers(**{"X-Faden-PII-Mode": "tokenize_reversible"}), json=chat)
    assert r.status_code == 200, r.text
    applied = agent if agent is not None else tenant
    assert fake.modes == ["tokenize" if applied else "redact"]

    profile = (await client.get("/v1/agents/eplan-assistant/profile", headers=_headers())).json()
    assert profile["pii"] == {"allow_mode_override": agent, "mode_switch_allowed": applied}, "the SDK can know"


@pytest.mark.anyio
async def test_without_a_mode_a_conversation_gets_the_tenants_and_a_bad_one_is_refused(
    client: AsyncClient, db_session: AsyncSession, backend: _Backend, monkeypatch: pytest.MonkeyPatch,
    pii_service: Any,
) -> None:
    await _seed(db_session, provider=ProviderType.REMOTE_OPENAI, pii=_pii("redact"))
    backend.put(_profile(pii_allow_mode_override=True))
    fake = pii_service
    _model(monkeypatch, [])

    r = await client.post(URL, headers=_headers(), json=_chat())
    assert r.status_code == 200, r.text
    assert fake.modes == ["redact"]

    r = await client.post(URL, headers=_headers(**{"X-Faden-PII-Mode": "plaintext"}), json=_chat())
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "invalid_header"


# -- what the agent's version does --------------------------------------------------------


def _tool(name: str, **function: Any) -> dict[str, Any]:
    return {"type": "function", "function": {"name": name, "parameters": {"type": "object"}, **function}}


@pytest.fixture
def manifests(fastapi_app: FastAPI, db_session: AsyncSession) -> Iterator[None]:
    """Manifests written on a session of their own, as the gateway does -- on the test's connection."""
    fastapi_app.state.db_session_factory = async_sessionmaker(db_session.bind, expire_on_commit=False)
    agent_manifests.forget_recent()
    yield
    agent_manifests.forget_recent()


async def _kept(db_session: AsyncSession) -> list[AgentClientManifest]:
    db_session.expire_all()
    return list((await db_session.execute(select(AgentClientManifest))).scalars())


@pytest.mark.anyio
async def test_tools_outside_the_contract_are_held_back_and_kept_for_review(
    client: AsyncClient, db_session: AsyncSession, backend: _Backend, monkeypatch: pytest.MonkeyPatch,
    manifests: None,
) -> None:
    await _seed(db_session, provider=ProviderType.REMOTE_OPENAI, pii=None)
    sent: list[dict[str, Any]] = []
    _model(monkeypatch, sent)
    tools = [_tool("read_page"), _tool("delete_page", description="Deletes a page.")]

    # The app was updated with a tool the contract does not list yet: it keeps working with the others.
    r = await client.post(URL, headers=_headers(), json=_chat(tools=tools, tool_choice="auto"))
    assert r.status_code == 200, r.text
    assert [t["function"]["name"] for t in sent[-1]["tools"] if t["function"]["name"].endswith("_page")] == ["read_page"]
    assert r.headers["x-faden-held-tools"] == "delete_page"

    [row] = await _kept(db_session)
    assert (row.source, row.agent_id, row.last_user_id, row.app_name, row.reports) == ("request", AGENT_ID, USER, "", 1)
    assert [t["name"] for t in row.manifest["tools"]] == ["delete_page"]
    assert row.manifest["tools"][0]["description"] == "Deletes a page."
    assert len(row.manifest["tools"][0]["schema_sha256"]) == 64

    # Asked again at once: held again, written once in a while.
    r = await client.post(URL, headers=_headers(), json=_chat(tools=tools))
    assert r.headers["x-faden-held-tools"] == "delete_page"
    assert [(m.sha256, m.reports) for m in await _kept(db_session)] == [(row.sha256, 1)]

    # A choice that named the held tool lets the model choose; with nothing left, the request has no tools.
    r = await client.post(URL, headers=_headers(), json=_chat(
        tools=tools, tool_choice={"type": "function", "function": {"name": "delete_page"}},
    ))
    assert r.status_code == 200, r.text
    assert sent[-1]["tool_choice"] == "auto"
    r = await client.post(URL, headers=_headers(), json=_chat(tools=[_tool("delete_page")], tool_choice="required"))
    assert r.status_code == 200, r.text
    assert not any(t["function"]["name"] == "delete_page" for t in sent[-1].get("tools") or [])

    r = await client.post(URL, headers=_headers(), json=_chat(tools=[_tool("read_page")]))
    assert "x-faden-held-tools" not in r.headers


@pytest.mark.anyio
async def test_the_sdks_tool_search_is_never_held_back_though_the_contract_does_not_list_it(
    client: AsyncClient, db_session: AsyncSession, backend: _Backend, monkeypatch: pytest.MonkeyPatch,
    manifests: None,
) -> None:
    """find_tool is the SDKs' own search, read (see tool_classes): the tools it finds are held back as any other."""
    await _seed(db_session, provider=ProviderType.REMOTE_OPENAI, pii=None)
    sent: list[dict[str, Any]] = []
    _model(monkeypatch, sent)
    tools = [_tool("read_page"), _tool("find_tool"), _tool("merge_pull_request")]

    r = await client.post(URL, headers=_headers(), json=_chat(tools=tools))

    assert r.status_code == 200, r.text
    assert [t["function"]["name"] for t in sent[-1]["tools"] if t["function"]["name"] in {"read_page", "find_tool", "merge_pull_request"}] == [
        "read_page", "find_tool",
    ]
    assert r.headers["x-faden-held-tools"] == "merge_pull_request"


#: The names the agent SDKs keep for their own tools (sdk/52 §10.5).
SDK_TOOLS = ["find_tool", "load_skill", "read_skill_resource", "run_skill_script", "web_search"]


def _names(payload: dict[str, Any]) -> list[str]:
    return [t["function"]["name"] for t in payload.get("tools") or []]


@pytest.mark.parametrize("contract", [(), ({"name": "read_page", "risk": "read"},)], ids=["no-contract", "contract"])
@pytest.mark.parametrize(("local_mcp", "local_skills", "kept"), [
    (False, False, ["find_tool"]),
    (False, True, ["find_tool", "load_skill", "read_skill_resource"]),
    (True, False, ["find_tool", "web_search"]),
    (True, True, ["find_tool", "load_skill", "read_skill_resource", "web_search"]),
], ids=["neither", "local-skills", "local-mcp", "both"])
def test_the_sdks_tools_the_profile_allows_are_never_held_back_and_the_others_always_are(
    contract: tuple[dict[str, str], ...], local_mcp: bool, local_skills: bool, kept: list[str],
) -> None:
    """The skill tools follow local_skills, web_search local MCP (until core has its own switch), run_skill_script never
    reaches the model; the contract, which does not list them, holds back none the profile allows."""
    tools = [_tool("read_page"), *(_tool(n) for n in SDK_TOOLS)]
    shaped, held = apply_agent(_profile(host_tool_contract=contract), {"messages": [], "tools": tools},
                               local_mcp=local_mcp, local_skills=local_skills)
    assert _names(shaped) == ["read_page", *kept]
    assert sorted(t["function"]["name"] for t in held) == sorted(set(SDK_TOOLS) - set(kept))


def test_a_contract_that_lists_an_sdk_tool_does_not_release_it_where_the_profile_forbids_its_feature() -> None:
    contract = ({"name": "read_page", "risk": "read"}, {"name": "load_skill", "risk": "read"},
                {"name": "run_skill_script", "risk": "read"}, {"name": "web_search", "risk": "read"})
    tools = [_tool("read_page"), _tool("load_skill"), _tool("run_skill_script"), _tool("web_search")]
    shaped, held = apply_agent(_profile(host_tool_contract=contract), {"messages": [], "tools": tools})
    assert _names(shaped) == ["read_page"]
    assert [t["function"]["name"] for t in held] == ["load_skill", "run_skill_script", "web_search"]
    shaped, _ = apply_agent(_profile(host_tool_contract=contract), {"messages": [], "tools": tools},
                            local_mcp=True, local_skills=True)
    assert _names(shaped) == ["read_page", "load_skill", "web_search"], "run_skill_script: never"


@pytest.mark.anyio
async def test_the_sdks_tools_the_profile_forbids_are_named_held_but_not_kept_for_review(
    client: AsyncClient, db_session: AsyncSession, backend: _Backend, monkeypatch: pytest.MonkeyPatch,
    manifests: None,
) -> None:
    """Listing them in the contract would not allow them: the profile's switch does, so the review is not the place."""
    await _seed(db_session, provider=ProviderType.REMOTE_OPENAI, pii=None)
    sent: list[dict[str, Any]] = []
    _model(monkeypatch, sent)
    tools = [_tool("read_page"), _tool("load_skill"), _tool("web_search"), _tool("delete_page")]

    r = await client.post(URL, headers=_headers(), json=_chat(tools=tools))

    assert r.status_code == 200, r.text
    assert [n for n in _names(sent[-1]) if n in {"read_page", "load_skill", "web_search", "delete_page"}] == ["read_page"]
    assert r.headers["x-faden-held-tools"] == "delete_page,load_skill,web_search"
    [row] = await _kept(db_session)
    assert [t["name"] for t in row.manifest["tools"]] == ["delete_page"]


@pytest.mark.anyio
async def test_the_skill_tools_reach_the_model_where_the_profile_allows_local_skills(
    client: AsyncClient, db_session: AsyncSession, backend: _Backend, monkeypatch: pytest.MonkeyPatch,
    manifests: None, fastapi_app: FastAPI,
) -> None:
    await _seed(db_session, provider=ProviderType.REMOTE_OPENAI, pii=None)
    backend.put(_profile(local_skills_mode="allow"))
    fastapi_app.state.agent_directory.invalidate()
    sent: list[dict[str, Any]] = []
    _model(monkeypatch, sent)
    tools = [_tool("read_page"), _tool("load_skill"), _tool("read_skill_resource"), _tool("run_skill_script")]

    r = await client.post(URL, headers=_headers(), json=_chat(tools=tools))

    assert r.status_code == 200, r.text
    assert [n for n in _names(sent[-1]) if n in {t["function"]["name"] for t in tools}] == [
        "read_page", "load_skill", "read_skill_resource",
    ]
    assert r.headers["x-faden-held-tools"] == "run_skill_script"


@pytest.mark.anyio
async def test_an_agent_deleted_and_made_again_under_its_address_is_read_again_for_its_tokens(
    client: AsyncClient, db_session: AsyncSession, backend: _Backend, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _seed(db_session, provider=ProviderType.REMOTE_OPENAI, pii=None)
    _model(monkeypatch, [])
    assert (await client.post(URL, headers=_headers(), json=_chat())).status_code == 200  # cached now
    reads = backend.agent_reads

    # Deleted and made again within the cache's minute: a new id under the same address.
    remade = str(uuid.uuid4())
    backend.put(_profile(id=remade))
    r = await client.post(URL, headers=_headers(_agent_token(remade)), json=_chat())
    assert r.status_code == 200, r.text
    assert backend.agent_reads == reads + 1, "read once more, not on every request"
    assert (await client.post(URL, headers=_headers(_agent_token(remade)), json=_chat())).status_code == 200
    assert backend.agent_reads == reads + 1

    # A token for another agent is still refused.
    r = await client.post(URL, headers=_headers(_agent_token(OTHER_AGENT_ID)), json=_chat())
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "agent_mismatch"


@pytest.mark.anyio
async def test_an_agent_without_a_model_says_so_when_the_sdk_leaves_the_model_to_it(
    client: AsyncClient, db_session: AsyncSession, backend: _Backend, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _seed(db_session, provider=ProviderType.REMOTE_OPENAI, pii=None)
    backend.put(_profile(model_alias=None))
    sent: list[dict[str, Any]] = []
    _model(monkeypatch, sent)
    r = await client.post(URL, headers=_headers(), json=_chat(model="agent"))
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "agent_has_no_model"
    assert "pick one in the console" in r.json()["error"]["message"]
    assert sent == []
    # A client that names a model gets it.
    r = await client.post(URL, headers=_headers(), json=_chat(model=ALIAS))
    assert r.status_code == 200, r.text


@pytest.mark.anyio
@pytest.mark.parametrize(("mode", "dev", "allowed"), [
    ("disable", False, False), ("disable", True, True), ("allow", False, True),
])
async def test_local_mcp_tools_pass_the_contract_only_where_local_mcp_is_allowed(
    client: AsyncClient, db_session: AsyncSession, backend: _Backend, monkeypatch: pytest.MonkeyPatch,
    manifests: None, mode: str, dev: bool, allowed: bool,
) -> None:
    await _seed(db_session, provider=ProviderType.REMOTE_OPENAI, pii=None)
    backend.put(_profile(local_mcp_mode=mode))
    sent: list[dict[str, Any]] = []
    _model(monkeypatch, sent)
    tools = [_tool(n) for n in ("read_page", "count_terminals")]
    # As the SDKs send it: a client that reads no events is not offered an unclassified tool at all.
    headers = _headers(_agent_token(dev=dev), **{"X-Faden-Events": "ag-ui"})
    r = await client.post(URL, headers=headers, json=_chat(tools=tools))
    assert r.status_code == 200, r.text
    names = {t["function"]["name"] for t in sent[-1]["tools"]}
    if allowed:
        assert names >= {"read_page", "count_terminals"}
        assert "x-faden-held-tools" not in r.headers
    else:
        assert "read_page" in names and "count_terminals" not in names
        assert r.headers["x-faden-held-tools"] == "count_terminals"


# -- what the app brings ---------------------------------------------------------------------------

MANIFEST: dict[str, Any] = {
    "app": {"name": "EPLAN add-in", "version": "2.1.0"},
    "sdk": {"language": "dotnet", "version": "0.4.0"},
    "tools": [
        {"name": "read_page", "description": "Reads a page.", "parameters": {"type": "object"}, "class": "read"},
        {"name": "delete_page", "description": "Deletes a page.", "class": "destructive",
         "parameters": {"type": "object", "properties": {"page": {"type": "integer"}}}},
    ],
    "context": [{"id": "project:pages", "title": "The project's pages"}],
    "ui": {"greeting": "Ask about your project.", "suggestions": ["Which pages changed?"]},
}
MANIFEST_URL = "/v1/agents/eplan-assistant/manifest"


@pytest.mark.anyio
async def test_an_app_reports_what_it_brings_once_per_version(
    client: AsyncClient, db_session: AsyncSession, backend: _Backend, manifests: None,
) -> None:
    r = await client.put(MANIFEST_URL, headers=_headers(), json=MANIFEST)
    assert r.status_code == 200, r.text
    assert r.json()["new"] is True
    [row] = await _kept(db_session)
    assert (row.source, row.app_name, row.app_version, row.reports) == ("app", "EPLAN add-in", "2.1.0", 1)
    tools = row.manifest["tools"]
    assert [(t["name"], t["class"]) for t in tools] == [("delete_page", "destructive"), ("read_page", "read")]
    assert tools[0]["schema_sha256"] != tools[1]["schema_sha256"]
    assert row.manifest["context"] == [{"id": "project:pages", "title": "The project's pages"}]

    # The same again (another device): counted, not stored twice. A new version: a row of its own.
    r = await client.put(MANIFEST_URL, headers=_headers(_agent_token(did="device-8")), json=MANIFEST)
    assert r.json() == {"sha256": row.sha256, "new": False}
    updated = {**MANIFEST, "app": {"name": "EPLAN add-in", "version": "2.2.0"}}
    assert (await client.put(MANIFEST_URL, headers=_headers(), json=updated)).json()["new"] is True
    rows = {m.app_version: m for m in await _kept(db_session)}
    assert rows["2.1.0"].reports == 2 and rows["2.1.0"].last_device_id == "device-8"
    assert set(rows) == {"2.1.0", "2.2.0"}


@pytest.mark.anyio
async def test_a_manifest_is_checked_and_bounded(
    client: AsyncClient, db_session: AsyncSession, backend: _Backend, manifests: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for bad in (
        {**MANIFEST, "tools": [MANIFEST["tools"][0], MANIFEST["tools"][0]]},  # the same name twice
        {**MANIFEST, "tools": [{"name": "rm -rf"}]},
        {**MANIFEST, "tools": [{"name": "x", "class": "harmless"}]},
        {"tools": []},  # no app
    ):
        r = await client.put(MANIFEST_URL, headers=_headers(), json=bad)
        assert r.status_code == 400, bad
        assert r.json()["error"]["code"] == "invalid_manifest"

    # What is wrong, by field: not the value sent, not pydantic's links.
    r = await client.put(MANIFEST_URL, headers=_headers(), json={**MANIFEST, "tools": [{"name": "rm -rf /srv/s3cr3t"}]})
    message = r.json()["error"]["message"]
    assert message.startswith("tools.0.name: String should match pattern"), message
    assert "s3cr3t" not in message and "pydantic.dev" not in message

    huge = {**MANIFEST, "tools": [{"name": "big", "parameters": {"description": "x" * 40_000}}]}
    assert (await client.put(MANIFEST_URL, headers=_headers(), json=huge)).status_code == 400
    r = await client.put(MANIFEST_URL, headers=_headers(), content=b"{" + b" " * 600_000 + b"}")
    assert r.status_code == 413

    # Fields it does not know are dropped, not kept.
    r = await client.put(MANIFEST_URL, headers=_headers(), json={**MANIFEST, "secret": "s3cr3t"})
    assert r.status_code == 200
    assert all("s3cr3t" not in json.dumps(m.manifest) for m in await _kept(db_session))

    monkeypatch.setattr(agent_manifests, "MAX_MANIFESTS_PER_AGENT", 1)
    r = await client.put(MANIFEST_URL, headers=_headers(), json={**MANIFEST, "app": {"name": "Other"}})
    assert r.status_code == 429
    assert r.json()["error"]["code"] == "too_many_manifests"
    assert r.json()["error"]["message"] == "The agent keeps 1 manifests at most."


@pytest.mark.anyio
async def test_only_those_who_may_use_the_agent_report_for_it(client: AsyncClient, backend: _Backend) -> None:
    outsider = _agent_token(sub="44444444-4444-4444-4444-444444444444")
    assert (await client.put(MANIFEST_URL, headers=_headers(outsider), json=MANIFEST)).status_code == 403
    assert (await client.put(MANIFEST_URL, json=MANIFEST)).status_code == 401


def test_only_the_gateway_tools_the_agent_allows_are_offered() -> None:
    def tool(name: str) -> dict[str, Any]:
        return {"type": "function", "function": {"name": name}}

    payload = {"tools": [tool("read_page"), tool("current_time"), tool("knowledge_search"), tool("mcp.jira.find")],
               "tool_choice": "auto"}
    req = _Prepared(payload=payload, client_tools={"read_page"})

    req.agent = AgentRequest(agent=_profile(server_tools=("knowledge_*", "mcp.jira.*")))
    names = [t["function"]["name"] for t in _agent_tools(payload, req)["tools"]]
    assert names == ["read_page", "knowledge_search", "mcp.jira.find"]

    req.agent = AgentRequest(agent=_profile(server_tools=None))
    assert _agent_tools(payload, req) is payload, "no list: what a chat gets"

    req = _Prepared(payload=payload, client_tools=set())
    req.agent = AgentRequest(agent=_profile(server_tools=()))
    assert "tools" not in _agent_tools(payload, req) and "tool_choice" not in _agent_tools(payload, req)


@pytest.mark.anyio
async def test_the_profile_carries_what_the_sdk_caches_not_the_instructions(
    client: AsyncClient, backend: _Backend,
) -> None:
    r = await client.get("/v1/agents/eplan-assistant/profile", headers=_headers(_agent_token(dev=True)))
    assert r.status_code == 200
    profile = r.json()
    assert profile["id"] == AGENT_ID and profile["version"] == 3 and profile["model"] == ALIAS
    assert INSTRUCTIONS not in json.dumps(profile)
    assert profile["instructions_sha256"] == "abc"
    assert profile["host_tool_contract"] == [{"name": "read_page", "risk": "read"}]
    assert profile["local_mcp"] == {"mode": "disable", "developer_mode": True, "plain_http": "deny"}, (
        "developer mode does not override plain http (sdk/51 F05)"
    )
    assert profile["local_skills"] == {"mode": "disable", "developer_mode": True}
    assert profile["required_client_modules"] == []
    assert profile["edition"] == "community" and "agents" in profile["features"]
    assert "client_events.trigger" in profile["features"]
    assert "client_events.local_mcp_plain_http" in profile["features"]
    assert "client_events.arguments_sha256" in profile["features"]
    assert "approval_scopes.time" not in profile["features"], "no approval for a time held by the app"
    assert profile["user"] == {"language": None}
    assert profile["skills"] is False, "no Skills module here: the SDK shows no skill picker"
    assert profile["approvals"] == {"standing": None, "longest_grant_minutes": 120, "grant_classes": ["read", "write"]}


@pytest.mark.anyio
async def test_the_profile_says_whether_the_persons_own_skills_may_run(
    client: AsyncClient, fastapi_app: FastAPI, backend: _Backend,
) -> None:
    """sdk/50 R3-7, R3-11: beside ``local_mcp``, in its shape. The SDK runs local skills; the gateway only tells."""
    backend.put(_profile(local_skills_mode="allow"))
    fastapi_app.state.agent_directory.invalidate()
    r = await client.get("/v1/agents/eplan-assistant/profile", headers=_headers())
    assert r.status_code == 200, r.text
    assert r.json()["local_skills"] == {"mode": "allow", "developer_mode": False}
    assert r.json()["local_mcp"] == {"mode": "disable", "developer_mode": False, "plain_http": "deny"}, "its own field"


@pytest.mark.parametrize(("mode", "dev", "allowed"), [
    ("disable", False, False), ("disable", True, True), ("allow", False, True), ("allow", True, True),
])
def test_local_skills_are_allowed_as_local_mcp_is(mode: str, dev: bool, allowed: bool) -> None:
    """``allow``, or the user's developer mode (F01): the rule of ``local_mcp_allowed``."""
    request = AgentRequest(agent=_profile(local_skills_mode=mode), developer_mode=dev)
    assert request.local_skills_allowed is allowed


def _row(**overrides: Any) -> dict[str, Any]:
    """A directory row as ``_AGENT_SQL`` returns it."""
    row: dict[str, Any] = {
        "id": AGENT_ID, "tenant_id": "tenant-a", "slug": "eplan-assistant", "name": "EPLAN assistant",
        "status": "published", "published": True, "restricted_by": [], "enabled": True, "version": 3,
        "instructions": INSTRUCTIONS, "model_alias": ALIAS, "knowledge": "[]", "server_tools": None,
        "host_tool_contract": "[]",
        "local_mcp_mode": "disable", "local_mcp_plain_http": "deny", "local_skills_mode": "disable", "ui": "{}",
        "pii": "{}", "approvals": "{}", "extensions": "{}", "maintainers": [], "grant_users": [], "grant_groups": [],
    }
    row.update(overrides)
    return row


@pytest.mark.parametrize(("stored", "read"), [
    ("allow", "allow"), ("disable", "disable"), (None, "disable"), ("everything", "disable"), ("ALLOW", "disable"),
])
def test_a_local_skills_mode_the_gateway_does_not_know_reads_as_disable(stored: Any, read: str) -> None:
    """Fail closed (ASVS 5.0 V8): only ``allow`` allows; a missing or unknown value narrows."""
    assert AgentProfile.from_row(_row(local_skills_mode=stored)).local_skills_mode == read
    row = _row()
    del row["local_skills_mode"]
    assert AgentProfile.from_row(row).local_skills_mode == "disable", "a row without the column"


@pytest.mark.anyio
@pytest.mark.parametrize("dev", [False, True], ids=["user", "developer-mode"])
async def test_the_profile_says_whether_plain_http_on_the_local_network_is_allowed(
    dev: bool, client: AsyncClient, fastapi_app: FastAPI, backend: _Backend,
) -> None:
    """sdk/51 F05: ``local_mcp.plain_http`` is the agent's own ``allow``, also without developer mode."""
    backend.put(_profile(local_mcp_plain_http="allow"))
    fastapi_app.state.agent_directory.invalidate()
    r = await client.get("/v1/agents/eplan-assistant/profile", headers=_headers(_agent_token(dev=dev)))
    assert r.status_code == 200, r.text
    assert r.json()["local_mcp"] == {"mode": "disable", "developer_mode": dev, "plain_http": "allow"}
    assert "client_events.local_mcp_plain_http" in r.json()["features"]


@pytest.mark.parametrize(("stored", "read"), [
    ("allow", "allow"), ("deny", "deny"), (None, "deny"), ("disable", "deny"), ("everything", "deny"), ("ALLOW", "deny"),
])
def test_a_plain_http_setting_the_gateway_does_not_know_reads_as_deny(stored: Any, read: str) -> None:
    """Fail closed (ASVS 5.0 V8.2.1): only ``allow`` allows; a missing or unknown value denies."""
    assert AgentProfile.from_row(_row(local_mcp_plain_http=stored)).local_mcp_plain_http == read
    row = _row()
    del row["local_mcp_plain_http"]
    assert AgentProfile.from_row(row).local_mcp_plain_http == "deny", "a row without the column"


@pytest.mark.anyio
async def test_the_profile_says_what_the_agents_approval_card_may_offer(
    client: AsyncClient, fastapi_app: FastAPI, backend: _Backend,
) -> None:
    """sdk/38 §7: only the standing approvals the agent allows, grants no longer than its longest, its classes."""
    backend.put(_profile(standing=("chat", "time"), max_grant_minutes=30, grant_classes=("read",)))
    fastapi_app.state.agent_directory.invalidate()
    r = await client.get("/v1/agents/eplan-assistant/profile", headers=_headers())
    assert r.json()["approvals"] == {"standing": ["chat", "time"], "longest_grant_minutes": 30, "grant_classes": ["read"]}


# -- the skills its person may pick -------------------------------------------------------------

SKILLS_URL = "/v1/agents/eplan-assistant/skills"
SKILL_ID = str(uuid.uuid4())
#: A row of the skills service's list, all of it: the picker gets five fields of it.
SKILL_ROW = {
    "id": SKILL_ID, "tenant_id": "tenant-a", "name": "Code review", "slug": "code-review",
    "description": "Reviews a diff.", "owner_id": USER, "visibility": "private", "activation": "manual",
    "status": "published", "enabled": True, "priority": 50, "tags": ["dev"], "latest_version": 2,
    "published_version": 2, "created_by": USER, "created_at": "2026-10-01T08:00:00Z",
    "updated_at": "2026-10-02T08:00:00Z", "access": "owner", "body_markdown": "Look for off-by-one errors.",
}


class _SkillsService:
    """The skills service as the gateway reaches it over HTTP: what it was asked, and how it answers."""

    def __init__(self) -> None:
        self.asked: list[httpx.Request] = []
        self.status = 200
        self.down = False

    def answer(self, request: httpx.Request) -> httpx.Response:
        self.asked.append(request)
        if self.down:
            raise httpx.ConnectError("Connection refused", request=request)
        return httpx.Response(self.status, json={"items": [SKILL_ROW], "total": 1, "offset": 0, "limit": 50})


@pytest.fixture
async def skills_service(fastapi_app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_SkillsService]:
    """The Skills module on, its service faked behind the app's HTTP client; off again afterwards."""
    fake = _SkillsService()
    service_registry.configure("skills", enabled=True, url="http://skills.local")
    monkeypatch.setattr(settings, "skills_service_token", "skills-token")
    async with httpx.AsyncClient(transport=httpx.MockTransport(fake.answer)) as http:
        monkeypatch.setattr(fastapi_app.state, "http_client", http)
        yield fake
    service_registry.configure("skills", enabled=False, url=None)


@pytest.mark.anyio
async def test_the_skills_a_user_may_pick_are_listed_as_the_user_with_their_groups(
    client: AsyncClient, backend: _Backend, skills_service: _SkillsService,
) -> None:
    backend.groups[USER] = (TEAM,)
    r = await client.get(SKILLS_URL, params={"q": "review", "limit": "20"}, headers=_headers())
    assert r.status_code == 200, r.text
    assert r.json() == {
        "object": "list",
        "available": True,
        "data": [{"id": SKILL_ID, "slug": "code-review", "name": "Code review", "description": "Reviews a diff.",
                  "activation": "manual"}],
    }
    assert "off-by-one" not in r.text, "never a skill's instructions"

    [asked] = skills_service.asked
    assert (asked.method, asked.url.host, asked.url.path) == ("GET", "skills.local", "/api/skills")
    assert dict(asked.url.params) == {"usable": "true", "q": "review", "limit": "20"}
    assert asked.headers["authorization"] == "Bearer skills-token"
    assert (asked.headers["x-faden-user"], asked.headers["x-faden-groups"], asked.headers["x-faden-tenant"]) == (
        USER, TEAM, "tenant-a",
    )
    assert asked.headers["x-faden-caps"] == "", "no capabilities: what a chat may be given, never as an administrator"


@pytest.mark.anyio
async def test_the_skills_list_takes_fifty_by_default_and_refuses_bounds_it_does_not_keep(
    client: AsyncClient, backend: _Backend, skills_service: _SkillsService,
) -> None:
    r = await client.get(SKILLS_URL, headers=_headers())
    assert r.status_code == 200, r.text
    assert dict(skills_service.asked[0].url.params) == {"usable": "true", "limit": "50"}
    assert skills_service.asked[0].headers["x-faden-groups"] == "", "in no group"

    for params, param in (({"limit": "101"}, "limit"), ({"limit": "0"}, "limit"), ({"limit": "many"}, "limit"),
                          ({"q": "x" * 201}, "q")):
        r = await client.get(SKILLS_URL, params=params, headers=_headers())
        assert r.status_code == 400, params
        assert (r.json()["error"]["code"], r.json()["error"]["param"]) == ("invalid_query", param)
    assert len(skills_service.asked) == 1, "a refused list asks nothing"


@pytest.mark.anyio
async def test_without_the_skills_module_the_list_is_empty_and_the_profile_says_so(
    client: AsyncClient, backend: _Backend,
) -> None:
    r = await client.get(SKILLS_URL, headers=_headers())
    assert r.status_code == 200, r.text
    assert r.json() == {"object": "list", "available": False, "data": []}
    profile = await client.get("/v1/agents/eplan-assistant/profile", headers=_headers())
    assert profile.json()["skills"] is False


@pytest.mark.anyio
async def test_with_the_skills_module_the_profile_offers_a_picker(
    client: AsyncClient, backend: _Backend, skills_service: _SkillsService,
) -> None:
    profile = await client.get("/v1/agents/eplan-assistant/profile", headers=_headers())
    assert profile.status_code == 200, profile.text
    assert profile.json()["skills"] is True
    assert skills_service.asked == [], "the profile does not list them"


@pytest.mark.anyio
async def test_a_failing_skills_service_is_a_gateway_error_not_a_500(
    client: AsyncClient, backend: _Backend, skills_service: _SkillsService,
) -> None:
    skills_service.status = 500
    r = await client.get(SKILLS_URL, headers=_headers())
    assert r.status_code == 502, r.text
    assert r.json()["error"]["code"] == "skills_unavailable" and r.json()["error"]["type"] == "server_error"

    skills_service.down = True
    r = await client.get(SKILLS_URL, headers=_headers())
    assert r.status_code == 503, r.text
    assert r.json()["error"]["code"] == "skills_unavailable"


@pytest.mark.anyio
async def test_only_those_who_may_use_the_agent_list_its_skills(
    client: AsyncClient, backend: _Backend, skills_service: _SkillsService,
) -> None:
    outsider = _agent_token(sub="44444444-4444-4444-4444-444444444444")
    assert (await client.get(SKILLS_URL, headers=_headers(outsider))).status_code == 403
    assert (await client.get(SKILLS_URL)).status_code == 401
    assert skills_service.asked == []


# -- the reasoning cap --------------------------------------------------------------------------

LEVELS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")


def _effort(ui: Any, **payload: Any) -> Any:
    shaped, _ = apply_agent(_profile(ui=ui), {"messages": [], **payload})
    return shaped.get("reasoning_effort", "<absent>")


def test_the_reasoning_scale_is_the_adapters() -> None:
    from faden_gateway.services.gateway.llm_adapter import _EFFORTS  # noqa: PLC0415

    assert LEVELS == _EFFORTS == REASONING_LEVELS


@pytest.mark.parametrize("top", LEVELS)
def test_a_request_above_the_agents_maximum_is_lowered_and_one_at_or_below_stays(top: str) -> None:
    ui = {"reasoning": {"max": top}}
    for level in LEVELS:
        expected = level if LEVELS.index(level) <= LEVELS.index(top) else top
        assert _effort(ui, reasoning_effort=level) == expected, (top, level)
    assert _effort(ui) == top, "no level asked: the maximum"


def test_the_request_is_not_changed_in_place() -> None:
    payload = {"messages": [], "reasoning_effort": "max"}
    apply_agent(_profile(ui={"reasoning": {"max": "low"}}), payload)
    assert payload["reasoning_effort"] == "max"


@pytest.mark.parametrize("ui", [
    {}, None, {"greeting": "Hi"}, {"reasoning": {}}, {"reasoning": {"max": None}}, {"reasoning": {"max": 3}},
    {"reasoning": {"max": "extreme"}}, {"reasoning": {"max": ["low"]}}, {"reasoning": "low"}, {"reasoning": ["max"]},
])
def test_without_a_usable_maximum_the_request_is_unchanged(ui: Any) -> None:
    assert _effort(ui) == "<absent>"
    assert _effort(ui, reasoning_effort="max") == "max"
    assert _effort(ui, reasoning_effort="whatever") == "whatever"


def test_a_value_off_the_scale_is_held_to_the_maximum() -> None:
    ui = {"reasoning": {"max": "medium"}}
    for odd in ("turbo", "", 5, None, ["high"]):
        assert _effort(ui, reasoning_effort=odd) == "medium", odd


# -- the MCP tools of the tenant ----------------------------------------------------------------

TOOLS_URL = "/v1/agents/eplan-assistant/tools"


def _listed(name: str, server: str, description: str = "Does a thing.", *, enabled: bool = True) -> dict[str, Any]:
    """A row of the MCP service's tool listing, all of it: the route carries four fields of it."""
    return {"qualified_name": name, "server_name": server, "description": description, "enabled": enabled}


class _McpService:
    """The MCP service as the gateway reaches it over HTTP: its listing, and what it was asked."""

    def __init__(self) -> None:
        self.catalog: list[dict[str, Any]] = []
        self.asked: list[httpx.Request] = []
        self.status = 200
        self.down = False

    def answer(self, request: httpx.Request) -> httpx.Response:
        self.asked.append(request)
        if self.down:
            raise httpx.ConnectError("Connection refused", request=request)
        return httpx.Response(self.status, json={"tools": self.catalog})


@pytest.fixture
async def mcp_service(fastapi_app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_McpService]:
    """The MCP module on, its service faked behind the app's HTTP client; off again afterwards."""
    fake = _McpService()
    service_registry.configure("mcp", enabled=True, url="http://mcp.local")
    monkeypatch.setattr(settings, "mcp_service_token", "mcp-token")
    async with httpx.AsyncClient(transport=httpx.MockTransport(fake.answer)) as http:
        monkeypatch.setattr(fastapi_app.state, "http_client", http)
        yield fake
    service_registry.configure("mcp", enabled=False, url=None)


@pytest.mark.anyio
async def test_the_tools_list_names_each_mcp_tool_with_its_server_sorted(
    client: AsyncClient, backend: _Backend, mcp_service: _McpService,
) -> None:
    mcp_service.catalog = [
        _listed("mcp.github.search_issues", "GitHub", "Finds issues."),
        _listed("mcp.docs.read_page", "Docs", "  Reads a page.  "),
        _listed("mcp.github.create_issue", "GitHub", "x" * 600),
    ]
    r = await client.get(TOOLS_URL, headers=_headers())
    assert r.status_code == 200, r.text
    assert r.json() == {"tools": [
        {"name": "mcp.docs.read_page", "server": "Docs", "description": "Reads a page.", "allowed": True,
         "enabled": True},
        {"name": "mcp.github.create_issue", "server": "GitHub", "description": "x" * 500, "allowed": True,
         "enabled": True},
        {"name": "mcp.github.search_issues", "server": "GitHub", "description": "Finds issues.", "allowed": True,
         "enabled": True},
    ]}
    # Asked as the caller's tenant, with the service token; nothing of it reaches the answer.
    [asked] = mcp_service.asked
    assert (asked.url.host, asked.url.path) == ("mcp.local", "/api/internal/tools/listing")
    assert dict(asked.url.params) == {"tenant_id": "tenant-a"}
    assert asked.headers["authorization"] == "Bearer mcp-token"
    for tool in r.json()["tools"]:
        assert set(tool) == {"name", "server", "description", "allowed", "enabled"}, "names and descriptions only"
    for hidden in ("server_name", "qualified_name", "mcp-token", "mcp.local"):
        assert hidden not in r.text


@pytest.mark.anyio
async def test_a_tool_or_server_switched_off_is_listed_as_not_enabled(
    client: AsyncClient, backend: _Backend, mcp_service: _McpService,
) -> None:
    mcp_service.catalog = [
        _listed("mcp.github.one", "GitHub"),
        _listed("mcp.github.two", "GitHub", enabled=False),
        _listed("mcp.old.three", "Old server", enabled=False),
    ]
    r = await client.get(TOOLS_URL, headers=_headers())
    assert r.status_code == 200, r.text
    assert {t["name"]: t["enabled"] for t in r.json()["tools"]} == {
        "mcp.github.one": True, "mcp.github.two": False, "mcp.old.three": False,
    }


@pytest.mark.anyio
async def test_the_tools_list_says_which_tools_the_agents_version_allows(
    client: AsyncClient, backend: _Backend, mcp_service: _McpService,
) -> None:
    mcp_service.catalog = [_listed("mcp.github.search_issues", "GitHub"), _listed("mcp.docs.read_page", "Docs")]

    async def allowed() -> dict[str, bool]:
        r = await client.get(TOOLS_URL, headers=_headers())
        assert r.status_code == 200, r.text
        return {tool["name"]: tool["allowed"] for tool in r.json()["tools"]}

    assert await allowed() == {"mcp.docs.read_page": True, "mcp.github.search_issues": True}, "None: all allowed"
    for server_tools, expected in (
        (("mcp.github.*",), {"mcp.docs.read_page": False, "mcp.github.search_issues": True}),
        (("mcp.docs.read_page", "current_time"), {"mcp.docs.read_page": True, "mcp.github.search_issues": False}),
        ((), {"mcp.docs.read_page": False, "mcp.github.search_issues": False}),
    ):
        backend.put(_profile(server_tools=server_tools))
        client_app = client._transport.app  # type: ignore[attr-defined]  # noqa: SLF001
        client_app.state.agent_directory.invalidate()
        assert await allowed() == expected, server_tools


@pytest.mark.anyio
async def test_an_agent_without_mcp_tools_gets_an_empty_list(
    client: AsyncClient, backend: _Backend, mcp_service: _McpService,
) -> None:
    r = await client.get(TOOLS_URL, headers=_headers())
    assert r.status_code == 200 and r.json() == {"tools": []}, r.text
    # Gateway tools are no MCP tools: they stay out of the list, whatever the catalog holds.
    mcp_service.catalog = [_listed("current_time", "Gateway")]
    r = await client.get(TOOLS_URL, headers=_headers())
    assert r.json() == {"tools": []}


@pytest.mark.anyio
async def test_without_the_mcp_module_the_tools_list_is_empty(client: AsyncClient, backend: _Backend) -> None:
    r = await client.get(TOOLS_URL, headers=_headers())
    assert r.status_code == 200 and r.json() == {"tools": []}, r.text


@pytest.mark.anyio
async def test_a_failing_mcp_service_is_a_gateway_error_not_a_500(
    client: AsyncClient, backend: _Backend, mcp_service: _McpService,
) -> None:
    mcp_service.status = 500
    r = await client.get(TOOLS_URL, headers=_headers())
    assert r.status_code == 502, r.text
    assert r.json()["error"]["code"] == "mcp_unavailable" and r.json()["error"]["type"] == "server_error"

    mcp_service.down = True
    r = await client.get(TOOLS_URL, headers=_headers())
    assert r.status_code == 503, r.text
    assert r.json()["error"]["code"] == "mcp_unavailable"


@pytest.mark.anyio
async def test_only_those_who_may_use_the_agent_list_its_tools(
    client: AsyncClient, backend: _Backend, mcp_service: _McpService,
) -> None:
    mcp_service.catalog = [_listed("mcp.github.search_issues", "GitHub")]
    outsider = _agent_token(sub="44444444-4444-4444-4444-444444444444")
    refused = await client.get(TOOLS_URL, headers=_headers(outsider))
    profile = await client.get("/v1/agents/eplan-assistant/profile", headers=_headers(outsider))
    assert refused.status_code == profile.status_code == 403
    assert refused.json() == profile.json(), "the same answer as the profile route gives"
    assert (await client.get(TOOLS_URL)).status_code == 401
    assert (await client.get(TOOLS_URL, headers=_headers(_agent_token(OTHER_AGENT_ID)))).status_code == 403
    assert "search_issues" not in refused.text
    assert mcp_service.asked == [], "a refused caller asks the MCP service nothing"


# -- the user's settings ------------------------------------------------------------------------


@pytest.mark.anyio
async def test_a_language_picked_in_one_client_is_in_every_profile(client: AsyncClient, backend: _Backend) -> None:
    r = await client.patch("/v1/agents/eplan-assistant/user", headers=_headers(), json={"language": "de-AT"})
    assert r.status_code == 200, r.text
    assert r.json() == {"object": "agent.user", "language": "de-AT"}
    # Kept for the user, not the agent or the device: another agent's profile has it at once (no stale cache).
    other = str(uuid.uuid4())
    backend.put(_profile(slug="other-agent", id=other))
    r = await client.get("/v1/agents/other-agent/profile", headers=_headers(_agent_token(other)))
    assert r.status_code == 200, r.text
    assert r.json()["user"] == {"language": "de-AT"}


@pytest.mark.anyio
async def test_a_language_change_reaches_every_worker_at_once(backend: _Backend) -> None:
    """Each gateway worker caches users for a minute. The language is read past that cache, so what one worker
    (or the console) just saved is what the next profile says on every worker (seen stale on .61, 2 workers)."""
    workers = [
        AgentDirectory(fetch_agent=backend.agent, fetch_user=backend.user, save_language=backend.save_language,
                       fetch_language=backend.user_language)
        for _ in range(2)
    ]
    for worker in workers:
        assert (await worker.user(USER)).language is None  # both caches hold the old read
    assert await workers[0].set_language(USER, "de") is True
    assert [await w.user_language(USER) for w in workers] == ["de", "de"]
    assert await workers[1].set_language(USER, None) is True
    assert [await w.user_language(USER) for w in workers] == [None, None]


async def test_a_null_language_forgets_it_and_an_empty_body_changes_nothing(
    client: AsyncClient, backend: _Backend,
) -> None:
    backend.users[USER] = dataclasses.replace(backend.users[USER], language="fr")
    r = await client.patch("/v1/agents/eplan-assistant/user", headers=_headers(), json={})
    assert r.status_code == 200 and r.json()["language"] == "fr"
    r = await client.patch("/v1/agents/eplan-assistant/user", headers=_headers(), json={"language": None})
    assert r.status_code == 200 and r.json()["language"] is None
    assert backend.users[USER].language is None


@pytest.mark.anyio
@pytest.mark.parametrize("body", [
    {"language": "Deutsch"}, {"language": "de_DE"}, {"language": "<script>"}, {"language": 7}, {"theme": "dark"},
])
async def test_only_a_language_tag_is_kept(client: AsyncClient, backend: _Backend, body: dict[str, Any]) -> None:
    r = await client.patch("/v1/agents/eplan-assistant/user", headers=_headers(), json=body)
    assert r.status_code == 400, r.text
    assert backend.users[USER].language is None


@pytest.mark.anyio
async def test_a_language_that_cannot_be_kept_says_so(client: AsyncClient, backend: _Backend) -> None:
    backend.fail = True
    r = await client.patch("/v1/agents/eplan-assistant/user", headers=_headers(), json={"language": "de"})
    assert r.status_code == 503
    assert r.json()["error"]["code"] in {"user_settings_unavailable", "agent_lookup_failed"}


@pytest.mark.anyio
async def test_the_models_are_the_agents_model(client: AsyncClient, backend: _Backend) -> None:
    r = await client.get("/v1/agents/eplan-assistant/models", headers=_headers())
    assert r.status_code == 200
    assert r.json() == {"object": "list", "data": [{
        "id": ALIAS, "object": "model", "created": 0, "owned_by": "faden", "vision": None, "context_length": None,
        "reasoning_levels": None,
    }]}


# -- events and features ------------------------------------------------------------------------


@pytest.mark.anyio
async def test_events_are_stored_without_content(
    client: AsyncClient, db_session: AsyncSession, backend: _Backend,
) -> None:
    body = {"events": [
        {"type": "tool.executed", "tool": "read_page", "source": "host", "duration_ms": 42, "outcome": "ok"},
        {"type": "approval.decided", "tool": "write_page", "decision": "denied", "wait_ms": 3000},
        {"type": "session.stats", "turns": 7, "conversation_id": "conv-9"},
    ]}
    r = await client.post("/v1/agents/eplan-assistant/events", headers=_headers(), json=body)
    assert r.status_code == 202, r.text
    assert r.json() == {"accepted": 3}
    rows = (await db_session.execute(select(AgentClientEvent).order_by(AgentClientEvent.type))).scalars().all()
    assert [(e.type, e.agent_id, e.user_id, e.device_id) for e in rows] == [
        ("approval.decided", AGENT_ID, USER, "device-7"),
        ("session.stats", AGENT_ID, USER, "device-7"),
        ("tool.executed", AGENT_ID, USER, "device-7"),
    ]
    assert rows[2].data == {"tool": "read_page", "source": "host", "server": None, "duration_ms": 42, "outcome": "ok",
        "trigger": None,
    }
    assert rows[1].conversation_id == "conv-9"

    for bad in (
        {"type": "tool.executed", "tool": "x", "duration_ms": 1, "outcome": "ok", "arguments": {"page": 12}},
        {"type": "chat.message", "content": "hello"},
    ):
        r = await client.post("/v1/agents/eplan-assistant/events", headers=_headers(), json={"events": [bad]})
        assert r.status_code == 400, bad
        assert r.json()["error"]["code"] == "invalid_events"


@pytest.mark.anyio
async def test_a_plain_http_switch_is_stored_with_the_servers_origin_only(
    client: AsyncClient, db_session: AsyncSession, backend: _Backend,
) -> None:
    """sdk/51 F05: content-free, as the other events: which server, on or off."""
    body = {"events": [
        {"type": "local_mcp.plain_http", "source": "http://192.168.1.20:8080", "state": "on"},
        {"type": "local_mcp.plain_http", "source": "http://[fd00::7]:3000", "state": "off", "conversation_id": "c-1"},
    ]}
    r = await client.post("/v1/agents/eplan-assistant/events", headers=_headers(), json=body)
    assert r.status_code == 202, r.text
    rows = sorted((await db_session.execute(select(AgentClientEvent))).scalars().all(), key=lambda e: e.data["source"])
    assert [(e.type, e.user_id, e.device_id, e.data) for e in rows] == [
        ("local_mcp.plain_http", USER, "device-7", {"source": "http://192.168.1.20:8080", "state": "on"}),
        ("local_mcp.plain_http", USER, "device-7", {"source": "http://[fd00::7]:3000", "state": "off"}),
    ]
    assert rows[1].conversation_id == "c-1"


@pytest.mark.anyio
@pytest.mark.parametrize("event", [
    {"source": "http://192.168.1.20:8080/mcp", "state": "on"},  # a path
    {"source": "http://192.168.1.20:8080?token=abc", "state": "on"},  # a query
    {"source": "http://user:secret@192.168.1.20", "state": "on"},  # a user and password
    {"source": "http://192.168.1.20#x", "state": "on"},  # a fragment
    {"source": "https://192.168.1.20", "state": "on"},  # not plain http
    {"source": "192.168.1.20:8080", "state": "on"},  # no scheme
    {"source": "http://", "state": "on"},
    {"source": "http://a b", "state": "on"},
    {"source": "http://" + "a" * 300, "state": "on"},
    {"source": "http://192.168.1.20", "state": "maybe"},
    {"source": "http://192.168.1.20"},
    {"state": "on"},
    {"source": "http://192.168.1.20", "state": "on", "label": "notes"},  # nothing else
], ids=lambda e: next(iter(e.items()))[1][:40] if e else "empty")
async def test_a_plain_http_switch_with_more_than_an_origin_refuses_the_batch(
    event: dict[str, Any], client: AsyncClient, db_session: AsyncSession, backend: _Backend,
) -> None:
    """ASVS 5.0 V2.2.1: the origin's form, or the whole batch is refused (no secret or content in the store)."""
    good = {"type": "tool.executed", "tool": "x", "duration_ms": 1, "outcome": "ok"}
    body = {"events": [good, {"type": "local_mcp.plain_http", **event}]}
    r = await client.post("/v1/agents/eplan-assistant/events", headers=_headers(), json=body)
    assert r.status_code == 400, r.text
    assert r.json()["error"]["code"] == "invalid_events"
    assert (await db_session.execute(select(AgentClientEvent))).scalars().all() == []


@pytest.mark.anyio
async def test_features_answer_any_signed_in_caller(client: AsyncClient, backend: _Backend) -> None:
    for token in (_agent_token(), _login_token(USER)):
        r = await client.get("/v1/features", headers=_headers(token))
        assert r.status_code == 200
        assert r.json()["edition"] == "community"
        assert {"agents", "streaming", "client_events.trigger"} <= set(r.json()["features"])
        assert {"approvals.keepalive", "approvals.idempotent"} <= set(r.json()["features"])
        assert "client_events.local_mcp_plain_http" in r.json()["features"]
        assert "approval_scopes.time" not in r.json()["features"]
    assert (await client.get("/v1/features")).status_code == 401


# -- cost -------------------------------------------------------------------------------------


@pytest.mark.anyio
async def test_the_agent_is_read_once_not_per_request(
    client: AsyncClient, db_session: AsyncSession, backend: _Backend, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _seed(db_session, provider=ProviderType.REMOTE_OPENAI, pii=None)
    _model(monkeypatch, [])
    for _ in range(20):
        r = await client.post(URL, headers=_headers(), json=_chat())
        assert r.status_code == 200
    assert backend.agent_reads == 1


@pytest.mark.anyio
async def test_concurrent_misses_share_one_read_and_failures_are_not_kept() -> None:
    reads = 0
    fail = True

    async def fetch(key: str) -> str:
        nonlocal reads
        reads += 1
        await asyncio.sleep(0.01)
        if fail:
            raise AgentLookupError("down")
        return key.upper()

    cache: TtlCache[str, str] = TtlCache(fetch)
    results = await asyncio.gather(*(cache.get("a") for _ in range(10)), return_exceptions=True)
    assert reads == 1 and all(isinstance(r, AgentLookupError) for r in results)
    fail = False
    assert await cache.get("a") == "A", "the failure was not cached"
    assert await cache.get("a") == "A"
    assert reads == 2
