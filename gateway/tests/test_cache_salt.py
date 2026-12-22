"""One prompt cache per person, or per team, on the gateway's own engines (cache_salt.py).

vLLM reuses the cached start of an earlier request only for a request with the same ``cache_salt``. These
tests hold the salt to what vLLM 0.31.0 takes, keep people (and teams) apart, and check that it reaches the
engine on both paths -- straight to vLLM and through LiteLLM -- and nowhere else: chats, embeddings and
reranks alike. An engine that refuses the field (vLLM 0.9 and 0.10 on their V0 engine) is asked for the
chat again without it -- but a client cannot make a refusal look like that one. No vLLM refuses it on an
embedding or a rerank, so these are never sent without it.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

import httpx
import jwt
import litellm
import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from litellm.llms.custom_httpx import http_handler, llm_http_handler
from litellm.llms.custom_httpx.http_handler import AsyncHTTPHandler
from sqlalchemy.ext.asyncio import AsyncSession

from faden_gateway.db.models.gateway import ProviderType
from faden_gateway.services.gateway import cache_salt, llm_adapter
from faden_gateway.services.gateway.llm_adapter import CompletionResult, LLMAdapter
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


# ── Embeddings and rerank ───────────────────────────────────────────

#: vLLM 0.9 and 0.10 on their V0 engine (protocol.py ``check_cache_salt_support``).
V0_REFUSAL = "Parameter 'cache_salt' is not supported with this instance of vLLM, which uses engine V0."
EMBEDDED = {
    "object": "list", "model": "emb", "data": [{"object": "embedding", "index": 0, "embedding": [0.1, 0.2]}],
    "usage": {"prompt_tokens": 2, "total_tokens": 2},
}
RANKED = {"id": "r", "model": "rr", "usage": {"total_tokens": 5},
          "results": [{"index": 1, "relevance_score": 0.9}, {"index": 0, "relevance_score": 0.1}]}


def _target(provider: ProviderType = ProviderType.VLLM) -> dict[str, Any]:
    return {
        "provider_type": provider, "base_url": "http://node:8000/v1", "api_key_encrypted": None,
        "litellm_provider": None, "litellm_model": None,
    }


class _Embedded:
    def model_dump(self) -> dict[str, Any]:
        return EMBEDDED


def _embeddings(monkeypatch: pytest.MonkeyPatch, *, refuse_salt: bool = False) -> list[dict[str, Any]]:
    """LiteLLM's embedding call, kept; with *refuse_salt*, a salted one is refused as a V0 engine does."""
    calls: list[dict[str, Any]] = []

    async def aembedding(**kwargs: Any) -> _Embedded:
        calls.append(kwargs)
        if refuse_salt and "cache_salt" in (kwargs.get("extra_body") or {}):
            raise litellm.exceptions.BadRequestError(V0_REFUSAL, model="emb", llm_provider="openai")
        return _Embedded()

    monkeypatch.setattr(litellm, "aembedding", aembedding)
    return calls


async def _embed(provider: ProviderType = ProviderType.VLLM, **changes: Any) -> Any:
    return await LLMAdapter().embedding(**{
        **_target(provider), "extra_params": None, "payload": {"model": "emb", "input": ["hi"]}, **changes,
    })


@pytest.mark.anyio
async def test_the_salt_reaches_a_vllm_embedding_model(monkeypatch: pytest.MonkeyPatch) -> None:
    """An embedding model on vLLM caches the start of its input too (decoder models, last-token pooling)."""
    calls = _embeddings(monkeypatch)
    given = {"extra_body": {"truncate_prompt_tokens": 8}, "cache_salt": "shared"}
    result = await _embed(extra_params=given, cache_salt="f" * 64)
    assert result.status_code == 200
    (call,) = calls
    assert call["extra_body"] == {"truncate_prompt_tokens": 8, "cache_salt": "f" * 64}
    assert "cache_salt" not in call


@pytest.mark.anyio
@pytest.mark.parametrize("provider", [ProviderType.REMOTE_OPENAI, ProviderType.REMOTE_CUSTOM, ProviderType.OLLAMA])
async def test_no_other_embedding_server_is_sent_the_salt(provider: ProviderType, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _embeddings(monkeypatch)
    await _embed(provider, cache_salt="f" * 64)
    (call,) = calls
    assert "cache_salt" not in call and "cache_salt" not in (call.get("extra_body") or {})


@pytest.mark.anyio
async def test_litellm_sends_the_embedding_salt_in_the_body() -> None:
    """Held against LiteLLM itself: an upgrade that drops extra_body on embeddings fails here."""
    from openai import AsyncOpenAI  # noqa: PLC0415

    seen: list[dict[str, Any]] = []

    def engine(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(200, json=EMBEDDED)

    openai_client = AsyncOpenAI(
        api_key="x", base_url="http://node:8000/v1", http_client=httpx.AsyncClient(transport=httpx.MockTransport(engine)),
    )
    await litellm.aembedding(
        model="openai/emb", input=["hi"], api_base="http://node:8000/v1", api_key="x", client=openai_client,
        extra_body={"cache_salt": "f" * 64},
    )
    assert seen[0]["cache_salt"] == "f" * 64


@pytest.mark.anyio
async def test_an_embedding_refused_for_its_salt_is_not_sent_without_it(monkeypatch: pytest.MonkeyPatch) -> None:
    """No vLLM refuses the field on an embedding: such a refusal is passed on, not obeyed."""
    calls = _embeddings(monkeypatch, refuse_salt=True)
    result = await _embed(cache_salt="f" * 64)
    assert result.status_code == 400
    assert [("cache_salt" in (c.get("extra_body") or {})) for c in calls] == [True]


def _reranker(monkeypatch: pytest.MonkeyPatch, *, refuse_salt: bool = False) -> list[dict[str, Any]]:
    """A vLLM that reranks, behind LiteLLM's real rerank path; it keeps the bodies it was sent."""
    seen: list[dict[str, Any]] = []

    def engine(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen.append(body)
        if refuse_salt and "cache_salt" in body:
            return httpx.Response(400, json={"object": "error", "message": V0_REFUSAL, "code": 400})
        return httpx.Response(200, json=RANKED)

    handler = AsyncHTTPHandler(transport=httpx.MockTransport(engine))
    monkeypatch.setattr(http_handler, "get_async_httpx_client", lambda **_: handler)
    monkeypatch.setattr(llm_http_handler, "get_async_httpx_client", lambda **_: handler)
    return seen


async def _rerank(provider: ProviderType = ProviderType.VLLM, **changes: Any) -> Any:
    return await LLMAdapter().rerank(**{
        **_target(provider), "extra_params": None, "requested_model": "rr", "query": "When?",
        "documents": ["Bananas.", "The launch is on 5 May."], **changes,
    })


@pytest.mark.anyio
async def test_the_salt_reaches_a_vllm_reranker_through_litellm(monkeypatch: pytest.MonkeyPatch) -> None:
    """LiteLLM builds a vLLM rerank body from fixed fields; the salt is added on its way out."""
    seen = _reranker(monkeypatch)
    result = await _rerank(cache_salt="g" * 64, top_n=1)
    assert result.status_code == 200, result.payload
    assert [(r["index"], r["relevance_score"]) for r in result.payload["results"]] == [(1, 0.9), (0, 0.1)]
    (body,) = seen
    assert body["cache_salt"] == "g" * 64
    assert body["query"] == "When?" and body["top_n"] == 1


@pytest.mark.anyio
@pytest.mark.parametrize("provider", [ProviderType.REMOTE_OPENAI, ProviderType.REMOTE_CUSTOM, ProviderType.LLAMACPP])
async def test_no_other_reranker_is_sent_the_salt(provider: ProviderType, monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _reranker(monkeypatch)
    await _rerank(provider, cache_salt="g" * 64)
    (body,) = seen
    assert "cache_salt" not in body


@pytest.mark.anyio
async def test_a_rerank_refused_for_its_salt_is_not_sent_without_it(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _reranker(monkeypatch, refuse_salt=True)
    result = await _rerank(cache_salt="g" * 64)
    assert result.status_code == 400, result.payload
    assert ["cache_salt" in body for body in seen] == [True]


# ── An engine that refuses the salt ─────────────────────────────────


@pytest.mark.anyio
async def test_a_streamed_chat_goes_again_without_a_refused_salt() -> None:
    seen: list[httpx.Request] = []

    def engine(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if "cache_salt" in json.loads(request.content):
            return httpx.Response(400, json={"object": "error", "message": V0_REFUSAL, "code": 400})
        return httpx.Response(200, headers={"content-type": "text/event-stream"},
                              content=_event({"content": "ok"}) + DONE)

    async with httpx.AsyncClient(transport=httpx.MockTransport(engine)) as http:
        chunks = await _stream(LLMAdapter(http_client=http), cache_salt="h" * 64)
    assert ["cache_salt" in json.loads(r.content) for r in seen] == [True, False]
    assert b'"ok"' in b"".join(chunks)


@pytest.mark.anyio
async def test_a_whole_answer_goes_again_without_a_refused_salt(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, Any]] = []

    async def answer(self: LLMAdapter, **kwargs: Any) -> CompletionResult:
        calls.append(kwargs)
        if "cache_salt" in (kwargs.get("extra_body") or {}):
            return CompletionResult(status_code=400, payload={"error": {"message": V0_REFUSAL}})
        return CompletionResult(status_code=200, payload={"choices": []})

    monkeypatch.setattr(LLMAdapter, "_non_stream_completion", answer)
    result = await LLMAdapter().completion(
        **_target(), extra_params=None, payload={"model": "qwen", "messages": [{"role": "user", "content": "hi"}]},
        cache_salt="i" * 64,
    )
    assert result.status_code == 200  # type: ignore[union-attr]
    assert ["cache_salt" in (c.get("extra_body") or {}) for c in calls] == [True, False]


@pytest.mark.anyio
async def test_another_refusal_keeps_the_salt() -> None:
    """Only the engine's refusal of the field itself drops the salt; any other refusal is the client's."""
    seen: list[httpx.Request] = []
    refusal = b'data: {"error": "This model\'s maximum context length is 8 tokens"}\n\n'
    async with _engine([refusal], seen, status=400) as http:
        await _stream(LLMAdapter(http_client=http), cache_salt="j" * 64)
    assert len(seen) == 1 and json.loads(seen[0].content)["cache_salt"] == "j" * 64


def test_only_vllms_own_refusal_of_the_field_drops_the_salt() -> None:
    refuses = llm_adapter._refuses_salt  # noqa: SLF001
    salted = {"model": "m", "messages": [{"role": "user", "content": "hi"}], "extra_body": {"cache_salt": "x" * 64}}
    assert refuses(400, V0_REFUSAL, salted)
    assert refuses(400, V0_REFUSAL, {**salted, "extra_body": None, "cache_salt": "x" * 64})
    assert not refuses(500, V0_REFUSAL, salted)
    assert not refuses(400, "Field cache_salt is not supported.", salted)
    assert not refuses(400, V0_REFUSAL.upper(), salted)
    named = {**salted, "messages": [{"role": "user", "content": "What is a CACHE_SALT?"}]}
    assert not refuses(400, V0_REFUSAL, named), "the request names the field itself"


@pytest.mark.anyio
@pytest.mark.parametrize(("content", "refusal"), [
    # vLLM repeats a content part type it does not know: here, the client's copy of the V0 sentence.
    ([{"type": V0_REFUSAL}], f"Unsupported chat content part type: {V0_REFUSAL!r}"),
    ("hi", "Field cache_salt is not supported."),
])
async def test_a_client_cannot_talk_the_gateway_out_of_the_salt(content: Any, refusal: str) -> None:
    """A refusal that is not vLLM's own of the field leaves the salt on (ASVS 5.0 V8.2.2).

    Without the salt the request would meet the cache of every request that has none.
    """
    seen: list[httpx.Request] = []

    def engine(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(400, json={"object": "error", "message": refusal, "code": 400})

    async with httpx.AsyncClient(transport=httpx.MockTransport(engine)) as http:
        await _stream(
            LLMAdapter(http_client=http), cache_salt="k" * 64,
            payload={"model": "qwen", "messages": [{"role": "user", "content": content}]},
        )
    assert seen
    assert all(json.loads(r.content)["cache_salt"] == "k" * 64 for r in seen)


@pytest.mark.anyio
async def test_a_rerank_body_that_cannot_take_the_salt_is_not_sent() -> None:
    """Should LiteLLM post a rerank another way, it fails instead of going out without its salt."""
    sent: list[dict[str, Any]] = []

    class _Inner:
        async def post(self, url: str, **kwargs: Any) -> None:
            sent.append(kwargs)

    salted = llm_adapter._salted_rerank()(_Inner(), "l" * 64)  # noqa: SLF001
    with pytest.raises(RuntimeError, match="cache salt"):
        await salted.post("http://node:8000/v1/rerank", content=b'{"query": "When?"}')
    assert sent == []


@pytest.mark.anyio
@pytest.mark.parametrize(("endpoint", "task", "body"), [
    ("/v1/embeddings", "embeddings", {"input": "The same long start"}),
    ("/v1/rerank", "scoring", {"query": "The same long start", "documents": ["a", "b"]}),
])
async def test_each_persons_embeddings_and_reranks_carry_their_own_salt(
    endpoint: str, task: str, body: dict[str, Any], *,
    fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    salts: list[str | None] = []

    async def embedding(self: LLMAdapter, **kwargs: Any) -> CompletionResult:
        salts.append(kwargs.get("cache_salt"))
        return CompletionResult(status_code=200, payload=EMBEDDED)

    async def rerank(self: LLMAdapter, **kwargs: Any) -> CompletionResult:
        salts.append(kwargs.get("cache_salt"))
        return CompletionResult(status_code=200, payload={
            "id": "r", "results": [{"index": 0, "relevance_score": 0.5}, {"index": 1, "relevance_score": 0.4}],
            "meta": {"billed_units": {"total_tokens": 3}},
        })

    monkeypatch.setattr(LLMAdapter, "embedding", embedding)
    monkeypatch.setattr(LLMAdapter, "rerank", rerank)
    await _seed(db_session, provider=ProviderType.VLLM, pii=None, node_metadata={"task": task})
    for user in ("user-1", "user-2"):
        r = await client.post(endpoint, headers={"Authorization": f"Bearer {_token_of(user)}"},
                              json={"model": ALIAS, **body})
        assert r.status_code == 200, r.text
    assert salts == [_salt("user-1"), _salt("user-2")]
