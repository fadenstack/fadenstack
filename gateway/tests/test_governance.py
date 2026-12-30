"""Governance outcomes (02 §11, 04 §8): one contract, whatever check objects.

Core runs no content checks: a check stands in for an EE content policy here.
Core's own check, the tenant's tool rules, is tested as it ships.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator, Iterator
from typing import Any

import httpx
import openai
import pytest
from fakeredis import FakeServer
from fakeredis.aioredis import FakeRedis
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from faden_gateway.db.models.gateway import (
    ChatMessage,
    ChatSession,
    LLMGatewayRequestLog,
    PolicyDecisionRecord,
    ProviderType,
    TenantLLMPolicy,
    ToolClassification,
    ToolRule,
)
from faden_gateway.services.extensions import load_plugin, registry
from faden_gateway.services.gateway import governance as gov
from faden_gateway.services.gateway import tool_classes
from faden_gateway.services.gateway.llm_adapter import CompletionResult, LLMAdapter
from faden_gateway.services.gateway.service import ToolModeCheck
from faden_gateway.settings import settings
from tests.test_gateway_knowledge_tools import (
    CAN_CALL_TOOLS,
    WEATHER,
    _call,
    _Knowledge,
    _Model,
    _say,
    _tool_names,
)
from tests.test_gateway_pipeline_combined import (
    ALIAS,
    TEST_JWT_SECRET,
    _install_pii,
    _Observability,
    _pii,
    _seed,
    _token,
)

EVENTS = {"X-Faden-Events": "ag-ui"}
SECRET = "the merger code is BLUEBIRD"


class _Policy:
    """A content policy, as EE would register one."""

    name = "test_policy"

    def __init__(self, *, stages: set[gov.GovernanceStage], word: str, window: int = 8) -> None:
        self.stages = frozenset(stages)
        self.word = word
        self.output_window_chars = window if gov.GovernanceStage.OUTPUT in stages else 0
        self.seen: list[gov.GovernanceContext] = []

    async def check(self, ctx: gov.GovernanceContext) -> gov.GovernanceDecision | None:
        self.seen.append(ctx)
        text = ctx.text or json.dumps(list(ctx.messages))
        if self.word.lower() not in text.lower():
            return None
        return gov.GovernanceDecision(
            outcome="block", policy_id="p-7", category="confidential",
            message="Project names stay out of the assistant.", policy_name="Codename list v3",
        )


@pytest.fixture(autouse=True)
def _clean() -> Iterator[None]:
    saved = list(registry.governance_checks)
    gov.tool_rules.invalidate()
    tool_classes.class_rules.invalidate()
    yield
    registry.governance_checks[:] = saved
    gov.tool_rules.invalidate()
    tool_classes.class_rules.invalidate()


def _headers(token: str | None = None, **extra: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token or _token()}", **extra}


def _other_tenant_token() -> str:
    import jwt  # noqa: PLC0415

    return jwt.encode({"sub": "user-1", "tenant_id": "tenant-b"}, TEST_JWT_SECRET, algorithm="HS256")


async def _setup(fastapi_app: FastAPI, db: AsyncSession) -> uuid.UUID:
    await _seed(db, provider=ProviderType.VLLM, pii=None, node_metadata=CAN_CALL_TOOLS)
    fastapi_app.state.gateway_observability = _Observability()
    sess = ChatSession(tenant_id="tenant-a", user_id="user-1", title="t")
    db.add(sess)
    await db.flush()
    return sess.id


async def _messages(db: AsyncSession, sid: uuid.UUID) -> list[ChatMessage]:
    return list((await db.execute(
        select(ChatMessage).where(ChatMessage.session_id == sid).order_by(ChatMessage.created_at),
    )).scalars().all())


async def _decisions(db: AsyncSession) -> list[PolicyDecisionRecord]:
    return list((await db.execute(
        select(PolicyDecisionRecord).order_by(PolicyDecisionRecord.created_at),
    )).scalars().all())


def _faden(raw: str) -> list[dict[str, Any]]:
    return [json.loads(b.split("data: ", 1)[1]) for b in raw.split("\n\n") if b.startswith("event: faden\n")]


def _data(raw: str) -> list[Any]:
    out: list[Any] = []
    for block in raw.split("\n\n"):
        if block.startswith("data: "):
            out.append("[DONE]" if block == "data: [DONE]" else json.loads(block[6:]))
    return out


def _text(raw: str) -> str:
    return "".join(
        (c.get("delta") or {}).get("content") or ""
        for e in _data(raw) if isinstance(e, dict) for c in e.get("choices", [])
    )


# -- no checks: nothing changes -----------------------------------------------------------


@pytest.mark.anyio
async def test_without_an_output_check_the_stream_is_passed_through_untouched() -> None:
    from faden_gateway.services.gateway.service import GatewayService, _Prepared  # noqa: PLC0415

    async def stream() -> AsyncIterator[bytes]:
        yield b"data: {}\n\n"

    original = stream()
    service = object.__new__(GatewayService)
    req = _Prepared(payload={})
    req.checks = [_Policy(stages={gov.GovernanceStage.INPUT}, word="x")]
    kept = service._govern_output(  # noqa: SLF001
        req, original, auth=None, request_id="r", model_alias="m",  # type: ignore[arg-type]
    )
    assert kept is original, "no buffering unless a check reads answers"


# -- a refused prompt ---------------------------------------------------------------------


@pytest.mark.anyio
async def test_a_refused_prompt_is_a_422_with_the_notice_and_leaves_no_text(
    fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    sid = await _setup(fastapi_app, db_session)
    registry.governance_checks.append(_Policy(stages={gov.GovernanceStage.INPUT}, word="bluebird"))
    model = _Model(monkeypatch, _say("Hello."))

    r = await client.post("/v1/chat/completions", headers=_headers(), json={
        "model": ALIAS, "session_id": str(sid), "messages": [{"role": "user", "content": SECRET}],
    })
    assert r.status_code == 422
    body = r.json()
    assert body["error"] == {"type": "governance_error", "code": "policy_blocked", "param": None,
                             "message": "Project names stay out of the assistant."}
    notice = body["faden"]["governance"]
    assert (notice["outcome"], notice["stage"], notice["category"]) == ("prompt_blocked", "input", "confidential")
    assert notice["session_id"] == str(sid) and notice["message_id"] and notice["decision_id"]
    assert "Codename" not in r.text, "the policy's name stays with auditors"
    assert model.sent == [], "the model never saw it"

    [stored] = await _messages(db_session, sid)
    assert (stored.role, stored.status, stored.content) == ("user", "blocked_input", "")
    assert str(stored.id) == notice["message_id"] and str(stored.decision_id) == notice["decision_id"]
    [decision] = await _decisions(db_session)
    assert (decision.stage, decision.outcome, decision.policy_id, decision.policy_name) == (
        "input", "block", "p-7", "Codename list v3")
    assert decision.content_hmac == stored.content_hmac and len(decision.content_hmac or "") == 64
    for row in (stored, decision):
        assert "BLUEBIRD" not in json.dumps({k: str(v) for k, v in vars(row).items()})

    log = (await db_session.execute(select(LLMGatewayRequestLog))).scalars().all()
    assert [(row.status_code, row.error_code) for row in log] == [(422, "policy_blocked")]


@pytest.mark.anyio
async def test_the_next_request_goes_on_and_the_model_never_sees_the_refused_turn(
    fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    sid = await _setup(fastapi_app, db_session)
    registry.governance_checks.append(_Policy(stages={gov.GovernanceStage.INPUT}, word="bluebird"))
    model = _Model(monkeypatch, _say("It is sunny."))
    ask = {"model": ALIAS, "session_id": str(sid)}
    refused = await client.post("/v1/chat/completions", headers=_headers(),
                                json={**ask, "messages": [{"role": "user", "content": SECRET}]})
    assert refused.status_code == 422

    r = await client.post("/v1/chat/completions", headers=_headers(),
                          json={**ask, "messages": [{"role": "user", "content": "How is the weather?"}]})
    assert r.status_code == 200 and r.json()["choices"][0]["message"]["content"] == "It is sunny."
    said = json.dumps(model.sent[0]["messages"])
    assert "BLUEBIRD" not in said and "How is the weather?" in said
    listed = (await client.get(f"/v1/sessions/{sid}/messages", headers=_headers())).json()["data"]
    assert (listed[0]["role"], listed[0]["status"], listed[0]["content"]) == ("user", "blocked_input", "")
    assert listed[0]["notice"] == "Project names stay out of the assistant."


@pytest.mark.anyio
async def test_the_same_prompt_has_the_same_hmac_in_a_tenant_and_another_elsewhere(
    fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _setup(fastapi_app, db_session)
    other = await db_session.get(TenantLLMPolicy, "tenant-a")
    assert other is not None
    db_session.add(TenantLLMPolicy(
        tenant_id="tenant-b", privacy_mode=other.privacy_mode, allowed_model_aliases=[ALIAS],
        allowed_provider_types=other.allowed_provider_types, rpm_limit=100, tpm_limit=1_000_000,
        created_at=other.created_at, updated_at=other.updated_at,
    ))
    await db_session.flush()
    registry.governance_checks.append(_Policy(stages={gov.GovernanceStage.INPUT}, word="bluebird"))
    _Model(monkeypatch)
    body = {"model": ALIAS, "messages": [{"role": "user", "content": SECRET}]}
    for token in (_token(), _token(), _other_tenant_token()):
        assert (await client.post("/v1/chat/completions", headers=_headers(token), json=body)).status_code == 422
    a1, a2, b = [d.content_hmac for d in await _decisions(db_session)]
    assert a1 == a2 != b


@pytest.mark.anyio
async def test_the_openai_client_raises_on_a_refused_prompt(
    fastapi_app: FastAPI, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _setup(fastapi_app, db_session)
    registry.governance_checks.append(_Policy(stages={gov.GovernanceStage.INPUT}, word="bluebird"))
    _Model(monkeypatch)
    http = httpx.AsyncClient(transport=httpx.ASGITransport(app=fastapi_app), base_url="http://test")
    client = openai.AsyncOpenAI(base_url="http://test/v1", api_key=_token(), http_client=http, max_retries=0)
    with pytest.raises(openai.UnprocessableEntityError) as refused:
        await client.chat.completions.create(model=ALIAS, messages=[{"role": "user", "content": SECRET}])
    assert refused.value.code == "policy_blocked"
    assert refused.value.body["code"] == "policy_blocked"  # type: ignore[index]
    await http.aclose()


# -- a refused answer ---------------------------------------------------------------------


@pytest.mark.anyio
async def test_a_refused_streamed_answer_ends_in_content_filter_and_is_not_stored(
    fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    sid = await _setup(fastapi_app, db_session)
    registry.governance_checks.append(_Policy(stages={gov.GovernanceStage.OUTPUT}, word="bluebird", window=8))
    answer = "Sure. The code name is BLUEBIRD, as agreed in May."
    _Model(monkeypatch, _say(answer))

    r = await client.post("/v1/chat/completions", headers=_headers(**EVENTS), json={
        "model": ALIAS, "stream": True, "session_id": str(sid),
        "messages": [{"role": "user", "content": "What is the code name?"}],
    })
    assert r.status_code == 200
    assert "BLUEBIRD" not in r.text, "nothing of the refused window was forwarded"
    shown = _text(r.text)
    assert answer.startswith(shown) and len(shown) < answer.index("BLUEBIRD")
    event = next(e for e in _faden(r.text) if e.get("name") == "faden.governance")
    assert event["value"]["outcome"] == "response_blocked" and event["value"]["stage"] == "output"
    data = _data(r.text)
    assert data[-1] == "[DONE]" and data[-2]["choices"][0]["finish_reason"] == "content_filter"

    user, reply = await _messages(db_session, sid)
    assert (user.status, user.content) == ("complete", "What is the code name?")
    assert (reply.role, reply.status, reply.content) == ("assistant", "blocked_output", ""), "not even the part shown"
    assert reply.content_hmac and str(reply.decision_id) == event["value"]["decision_id"]


@pytest.mark.anyio
async def test_a_refused_answer_keeps_the_question_in_context(
    fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    sid = await _setup(fastapi_app, db_session)
    registry.governance_checks.append(_Policy(stages={gov.GovernanceStage.OUTPUT}, word="bluebird"))
    model = _Model(monkeypatch, _say("It is BLUEBIRD."), _say("I cannot say."))
    ask = {"model": ALIAS, "session_id": str(sid)}
    await client.post("/v1/chat/completions", headers=_headers(),
                      json={**ask, "messages": [{"role": "user", "content": "What is the code name?"}]})
    await client.post("/v1/chat/completions", headers=_headers(),
                      json={**ask, "messages": [{"role": "user", "content": "Why not?"}]})
    users = [m["content"] for m in model.sent[1]["messages"] if m["role"] == "user"]
    assert users == ["What is the code name?\n\nWhy not?"], "the question stays, merged with the next"
    assert not any(m["role"] == "assistant" for m in model.sent[1]["messages"]), "the answer goes"


@pytest.mark.anyio
async def test_a_refused_whole_answer_is_a_200_with_content_filter_the_openai_client_reads(
    fastapi_app: FastAPI, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _setup(fastapi_app, db_session)
    registry.governance_checks.append(_Policy(stages={gov.GovernanceStage.OUTPUT}, word="bluebird"))
    _Model(monkeypatch, _say("It is BLUEBIRD."))
    http = httpx.AsyncClient(transport=httpx.ASGITransport(app=fastapi_app), base_url="http://test")
    client = openai.AsyncOpenAI(base_url="http://test/v1", api_key=_token(), http_client=http)
    raw = await client.chat.completions.with_raw_response.create(
        model=ALIAS, messages=[{"role": "user", "content": "What is the code name?"}],
    )
    answer = raw.parse()
    assert answer.choices[0].finish_reason == "content_filter" and answer.choices[0].message.content == ""
    notice = json.loads(raw.http_response.text)["faden"]["governance"]
    assert notice["outcome"] == "response_blocked" and "BLUEBIRD" not in raw.http_response.text
    await http.aclose()


class _TraceRecorder(_Observability):
    def __init__(self) -> None:
        super().__init__()
        self.outputs: list[Any] = []

    def record_success(self, *_: object, **kwargs: object) -> None:
        self.outputs.append(kwargs.get("output_payload"))


@pytest.mark.anyio
async def test_a_refused_whole_answer_reaches_the_trace_emptied_never_as_the_model_wrote_it(
    fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A trace with a content privacy mode keeps the answer it is given: it gets the refused one emptied."""
    sid = await _setup(fastapi_app, db_session)
    trace = _TraceRecorder()
    fastapi_app.state.gateway_observability = trace
    registry.governance_checks.append(_Policy(stages={gov.GovernanceStage.OUTPUT}, word="bluebird"))
    _Model(monkeypatch, _say("It is BLUEBIRD."), _say("It is the blue one."))
    ask = {"model": ALIAS, "session_id": str(sid)}

    r = await client.post("/v1/chat/completions", headers=_headers(),
                          json={**ask, "messages": [{"role": "user", "content": "What is the code name?"}]})
    assert r.status_code == 200 and r.json()["choices"][0]["finish_reason"] == "content_filter"
    refused = trace.outputs[-1]
    assert "BLUEBIRD" not in json.dumps(refused), "the refused text stays out of the trace"
    assert refused["choices"][0]["message"]["content"] == ""
    assert refused["choices"][0]["finish_reason"] == "content_filter"
    assert refused["id"] == "c" and "faden" not in refused, "the model's payload, emptied: not the client's copy"

    await client.post("/v1/chat/completions", headers=_headers(),
                      json={**ask, "messages": [{"role": "user", "content": "And the colour?"}]})
    allowed = trace.outputs[-1]
    assert allowed["choices"][0]["message"]["content"] == "It is the blue one.", "an allowed answer is traced as before"


def _model_says(monkeypatch: pytest.MonkeyPatch, *messages: dict[str, Any]) -> list[dict[str, Any]]:
    """The model answers with these choices; returns what it was sent."""
    sent: list[dict[str, Any]] = []

    async def completion(self: LLMAdapter, **kwargs: Any) -> Any:
        sent.append(kwargs["payload"])
        return CompletionResult(status_code=200, payload={
            "id": "c", "object": "chat.completion", "model": ALIAS,
            "choices": [{"index": i, "message": m, "finish_reason": "stop"} for i, m in enumerate(messages)],
            "usage": {"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8},
        })

    monkeypatch.setattr(LLMAdapter, "completion", completion)
    return sent


@pytest.mark.anyio
async def test_more_than_one_answer_is_refused_while_answers_are_checked_and_no_model_is_asked(
    fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    sid = await _setup(fastapi_app, db_session)
    registry.governance_checks.append(_Policy(stages={gov.GovernanceStage.OUTPUT}, word="bluebird"))
    sent = _model_says(monkeypatch, {"role": "assistant", "content": "It is BLUEBIRD."})
    for stream in (False, True):
        r = await client.post("/v1/chat/completions", headers=_headers(), json={
            "model": ALIAS, "session_id": str(sid), "n": 2, "stream": stream,
            "messages": [{"role": "user", "content": "What is the code name?"}],
        })
        assert r.status_code == 400, r.text
        error = r.json()["error"]
        assert (error["code"], error["param"]) == ("unsupported_parameter", "n")
    assert sent == [], "refused before any model is asked"
    assert await _messages(db_session, sid) == [], "and before anything is stored"


@pytest.mark.anyio
async def test_more_than_one_answer_is_still_allowed_without_an_answer_check(
    fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _setup(fastapi_app, db_session)
    sent = _model_says(monkeypatch, {"role": "assistant", "content": "One."}, {"role": "assistant", "content": "Two."})
    r = await client.post("/v1/chat/completions", headers=_headers(), json={
        "model": ALIAS, "n": 2, "messages": [{"role": "user", "content": "Count."}],
    })
    assert r.status_code == 200 and [c["message"]["content"] for c in r.json()["choices"]] == ["One.", "Two."]
    assert sent[0]["n"] == 2


@pytest.mark.anyio
async def test_every_choice_a_model_returns_is_checked_and_a_refusal_empties_them_all(
    fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A model that returns two choices unasked: the second is read too, and nothing of either leaves."""
    await _setup(fastapi_app, db_session)
    trace = _TraceRecorder()
    fastapi_app.state.gateway_observability = trace
    registry.governance_checks.append(_Policy(stages={gov.GovernanceStage.OUTPUT}, word="bluebird"))
    _model_says(monkeypatch, {"role": "assistant", "content": "I cannot say."},
             {"role": "assistant", "content": "It is BLUEBIRD."})
    r = await client.post("/v1/chat/completions", headers=_headers(), json={
        "model": ALIAS, "messages": [{"role": "user", "content": "What is the code name?"}],
    })
    assert r.status_code == 200 and "BLUEBIRD" not in r.text
    assert [(c["message"]["content"], c["finish_reason"]) for c in r.json()["choices"]] == [("", "content_filter")] * 2
    assert "BLUEBIRD" not in json.dumps(trace.outputs[-1]) and "cannot say" not in json.dumps(trace.outputs[-1])


@pytest.mark.anyio
async def test_an_answer_in_text_parts_is_checked_like_a_string(
    fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    sid = await _setup(fastapi_app, db_session)
    registry.governance_checks.append(_Policy(stages={gov.GovernanceStage.OUTPUT}, word="bluebird"))
    _model_says(monkeypatch, {"role": "assistant", "content": [
        {"type": "text", "text": "It is BLUE"}, {"type": "text", "text": "BIRD."},
    ]})
    r = await client.post("/v1/chat/completions", headers=_headers(), json={
        "model": ALIAS, "session_id": str(sid), "messages": [{"role": "user", "content": "What is the code name?"}],
    })
    assert r.status_code == 200 and "BIRD" not in r.text, "parts joined as written: a split word is still found"
    assert r.json()["choices"][0]["finish_reason"] == "content_filter"
    _user, reply = await _messages(db_session, sid)
    assert (reply.status, reply.content) == ("blocked_output", "")


@pytest.mark.anyio
async def test_text_parts_are_also_checked_joined_with_spaces_as_the_history_keeps_them(
    fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _setup(fastapi_app, db_session)
    registry.governance_checks.append(_Policy(stages={gov.GovernanceStage.OUTPUT}, word="is bluebird"))
    _model_says(monkeypatch, {"role": "assistant", "content": [
        {"type": "text", "text": "The code is"}, {"type": "text", "text": "BLUEBIRD."},
    ]})
    r = await client.post("/v1/chat/completions", headers=_headers(), json={
        "model": ALIAS, "messages": [{"role": "user", "content": "What is the code name?"}],
    })
    assert r.status_code == 200 and "BLUEBIRD" not in r.text
    assert r.json()["choices"][0]["finish_reason"] == "content_filter"


def _round_then_answer(monkeypatch: pytest.MonkeyPatch, said: str, call: dict[str, Any]) -> list[dict[str, Any]]:
    """Round one: text beside a gateway tool call; round two: the answer. Returns what the model was sent."""
    rounds = [{"role": "assistant", "content": said, "tool_calls": [call]}, {"role": "assistant", "content": "On 5 May."}]
    sent: list[dict[str, Any]] = []

    async def completion(self: LLMAdapter, **kwargs: Any) -> Any:
        sent.append(kwargs["payload"])
        message = rounds.pop(0)
        return CompletionResult(status_code=200, payload={
            "id": "c", "object": "chat.completion", "model": ALIAS,
            "choices": [{"index": 0, "message": message,
                         "finish_reason": "tool_calls" if message.get("tool_calls") else "stop"}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8},
        })

    monkeypatch.setattr(LLMAdapter, "completion", completion)
    return sent


@pytest.mark.anyio
async def test_text_beside_a_gateway_tool_call_is_checked_before_the_call_runs(
    fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _setup(fastapi_app, db_session)
    registry.governance_checks.append(_Policy(stages={gov.GovernanceStage.OUTPUT}, word="bluebird"))
    knowledge = _Knowledge(monkeypatch)
    sent = _round_then_answer(monkeypatch, "Looking up BLUEBIRD first.", _call("knowledge_search", {"query": "x"})[1])
    r = await client.post("/v1/chat/completions", headers=_headers(**EVENTS), json={
        "model": ALIAS, "messages": [{"role": "user", "content": "When is the launch?"}],
    })
    assert r.status_code == 200 and "BLUEBIRD" not in r.text, "not in the answer, not in a round event"
    assert r.json()["choices"][0]["finish_reason"] == "content_filter"
    assert knowledge.searches == [] and len(sent) == 1, "no call ran, no second round"
    assert r.json()["faden"]["governance"]["outcome"] == "response_blocked", "the client is told why"
    [decision] = await _decisions(db_session)
    assert (decision.stage, decision.outcome) == ("output", "block")


@pytest.mark.anyio
async def test_text_beside_a_tool_call_is_checked_with_the_pii_values_put_back(
    fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Tokenize mode: the model writes a token, the client would read the value. The check reads the value."""
    await _seed(db_session, provider=ProviderType.REMOTE_OPENAI, pii=_pii("tokenize_reversible"))
    fastapi_app.state.gateway_observability = _Observability()
    _install_pii(monkeypatch)
    registry.governance_checks.append(_Policy(stages={gov.GovernanceStage.OUTPUT}, word="alice"))
    knowledge = _Knowledge(monkeypatch)
    _round_then_answer(monkeypatch, "Asking about [PERSON_1] now.", _call("knowledge_search", {"query": "x"})[1])
    r = await client.post("/v1/chat/completions", headers=_headers(**EVENTS), json={
        "model": ALIAS, "messages": [{"role": "user", "content": "What does Alice lead?"}],
    })
    assert r.status_code == 200 and "Asking about" not in r.text, "the round's text stays out of the events"
    assert r.json()["choices"][0]["finish_reason"] == "content_filter" and knowledge.searches == []
    [decision] = await _decisions(db_session)
    assert (decision.stage, decision.outcome) == ("output", "block")


@pytest.mark.anyio
async def test_text_beside_a_gateway_tool_call_that_passes_lets_the_call_run(
    fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _setup(fastapi_app, db_session)
    registry.governance_checks.append(_Policy(stages={gov.GovernanceStage.OUTPUT}, word="bluebird"))
    knowledge = _Knowledge(monkeypatch)
    _round_then_answer(monkeypatch, "Looking it up.", _call("knowledge_search", {"query": "x"})[1])
    r = await client.post("/v1/chat/completions", headers=_headers(), json={
        "model": ALIAS, "messages": [{"role": "user", "content": "When is the launch?"}],
    })
    assert r.json()["choices"][0]["message"]["content"] == "On 5 May." and len(knowledge.searches) == 1


@pytest.mark.anyio
async def test_reasoning_and_a_refusal_are_checked_like_the_answer(
    fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _setup(fastapi_app, db_session)
    registry.governance_checks.append(_Policy(stages={gov.GovernanceStage.OUTPUT}, word="bluebird"))
    for message in (
        {"role": "assistant", "reasoning_content": "The code is BLUEBIRD.", "content": "I cannot say."},
        {"role": "assistant", "reasoning": "The code is BLUEBIRD.", "content": "I cannot say."},
        {"role": "assistant", "content": None, "refusal": "Not telling you BLUEBIRD."},
    ):
        _model_says(monkeypatch, message)
        r = await client.post("/v1/chat/completions", headers=_headers(), json={
            "model": ALIAS, "messages": [{"role": "user", "content": "What is the code name?"}],
        })
        assert r.status_code == 200 and "BLUEBIRD" not in r.text, message
        assert r.json()["choices"][0]["finish_reason"] == "content_filter"


@pytest.mark.anyio
async def test_streamed_reasoning_is_held_and_checked_like_the_answer(
    fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _setup(fastapi_app, db_session)
    registry.governance_checks.append(_Policy(stages={gov.GovernanceStage.OUTPUT}, word="bluebird", window=8))
    pieces = (({"role": "assistant", "reasoning_content": "The code "}, None),
              ({"reasoning_content": "is BLUEBIRD."}, None), ({"content": "I cannot say."}, "stop"))

    async def completion(self: LLMAdapter, **kwargs: Any) -> Any:
        async def chunks() -> AsyncIterator[bytes]:
            for delta, finish in pieces:
                body = {"id": "c", "object": "chat.completion.chunk", "model": ALIAS,
                        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
                yield f"data: {json.dumps(body)}\n\n".encode()
            yield b"data: [DONE]\n\n"
        return chunks()

    monkeypatch.setattr(LLMAdapter, "completion", completion)
    r = await client.post("/v1/chat/completions", headers=_headers(), json={
        "model": ALIAS, "stream": True, "messages": [{"role": "user", "content": "What is the code name?"}],
    })
    assert r.status_code == 200 and "BLUEBIRD" not in r.text, "reasoning is held until checked"
    data = _data(r.text)
    assert data[-1] == "[DONE]" and data[-2]["choices"][0]["finish_reason"] == "content_filter"


# -- tools ------------------------------------------------------------------------------------


async def _rule(
    db: AsyncSession, pattern: str, action: str, message: str, *, tenant: str = "tenant-a", priority: int = 10,
) -> None:
    db.add(ToolRule(tenant_id=tenant, name=f"rule for {pattern}", tool_pattern=pattern, action=action,
                    message=message, category="tool_rule", priority=priority, enabled=True))
    await db.flush()


@pytest.mark.anyio
async def test_a_refused_tool_call_is_told_to_the_model_and_to_the_client(
    fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _setup(fastapi_app, db_session)
    await _rule(db_session, "knowledge_*", "deny", "The knowledge base is closed this week.")
    knowledge = _Knowledge(monkeypatch)
    model = _Model(monkeypatch, _call("knowledge_search", {"query": "launch"}), _say("I could not search."))

    r = await client.post("/v1/chat/completions", headers=_headers(**EVENTS), json={
        "model": ALIAS, "stream": True, "messages": [{"role": "user", "content": "When is the launch?"}],
    })
    assert knowledge.searches == [], "not run"
    told = model.sent[1]["messages"][-1]
    assert told["role"] == "tool" and "The knowledge base is closed this week." in told["content"]
    [denied] = [e for e in _faden(r.text) if e.get("name") == "faden.tool_denied"]
    assert denied["value"]["toolCallName"] == "knowledge_search" and denied["value"]["toolCallId"] == "call_1"
    # The reason names the rule that decided, its pattern and level (F12).
    assert denied["value"]["message"] == (
        'The knowledge base is closed this week. (rule "knowledge_*", set by your administrator)'
    )
    assert denied["value"]["decidedBy"] == {
        "kind": "rule", "level": "admin", "action": "deny", "pattern": "knowledge_*",
        "ruleId": denied["value"]["decidedBy"]["ruleId"],
    }
    assert _text(r.text) == "I could not search."
    [decision] = await _decisions(db_session)
    assert (decision.stage, decision.tool_id, decision.outcome) == ("tool", "knowledge_search", "block")


@pytest.mark.anyio
async def test_a_client_tool_a_rule_refuses_is_not_offered(
    fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _setup(fastapi_app, db_session)
    await _rule(db_session, "get_weather", "deny", "No weather lookups.")
    model = _Model(monkeypatch, _say("I cannot look that up."))
    r = await client.post("/v1/chat/completions", headers=_headers(**EVENTS), json={
        "model": ALIAS, "stream": True, "tools": [WEATHER], "tool_choice": "auto",
        "messages": [{"role": "user", "content": "Weather?"}],
    })
    assert "get_weather" not in _tool_names(model.sent[0])
    assert _faden(r.text)[0]["name"] == "faden.tool_denied"


@pytest.mark.anyio
async def test_a_rule_in_another_tenant_does_not_apply(
    fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _setup(fastapi_app, db_session)
    await _rule(db_session, "*", "deny", "Nothing.", tenant="tenant-b")
    knowledge = _Knowledge(monkeypatch)
    _Model(monkeypatch, _call("knowledge_search", {"query": "launch"}), _say("On 5 May."))
    r = await client.post("/v1/chat/completions", headers=_headers(), json={
        "model": ALIAS, "messages": [{"role": "user", "content": "When?"}],
    })
    assert r.json()["choices"][0]["message"]["content"] == "On 5 May." and len(knowledge.searches) == 1


# -- rule precedence (38 D13, 39 F3): deny wins, then "Ask first", then allow ----------------------


#: What the user is told about an "Ask first" rule of these tests: its message, and which rule it is (F12).
_ASK_SAID = 'Searching needs your OK. (rule "knowledge_search", set by your administrator)'


def _rules(*specs: tuple[str, str, str]) -> gov.ToolRuleCheck:
    """Rules in priority order, each ``(pattern, action, message)``; their ids are r1, r2, ..."""
    return gov.ToolRuleCheck([
        gov.Rule(id=f"r{i}", name=f"rule {i}", pattern=pattern, action=action, message=message, category="tool_rule")
        for i, (pattern, action, message) in enumerate(specs, 1)
    ])


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("specs", "expected"),
    [
        ([("mcp.github.*", "allow", "GitHub is fine."), ("mcp.github.delete_repo", "deny", "Never delete repositories.")],
         ("block", "r2", "Never delete repositories.")),
        ([("mcp.github.*", "allow", "GitHub is fine."), ("mcp.github.delete_repo", "approval_required", "Ask first.")],
         ("approval_required", "r2", "Ask first.")),
        ([("mcp.github.*", "approval_required", "Ask for GitHub."), ("mcp.github.delete_repo", "deny", "Never.")],
         ("block", "r2", "Never.")),
        ([("mcp.github.delete_repo", "deny", "The first deny."), ("mcp.*", "deny", "The second deny.")],
         ("block", "r1", "The first deny.")),
        ([("mcp.github.*", "allow", "GitHub is fine."), ("mcp.slack.*", "deny", "No Slack.")],
         None),
    ],
    ids=["deny-behind-allow", "ask-behind-allow", "deny-behind-ask", "same-action-by-priority", "only-an-allow-matches"],
)
async def test_a_deny_wins_then_ask_first_then_allow_whatever_the_priority(
    specs: list[tuple[str, str, str]], expected: tuple[str, str, str] | None,
) -> None:
    ctx = gov.GovernanceContext(stage=gov.GovernanceStage.TOOL, tenant_id="t", user_id="u", agent_id=None,
                                session_id=None, request_id="r", tool_id="mcp.github.delete_repo")
    decision = await _rules(*specs).check(ctx)
    rule = '(rule "mcp.github.delete_repo", set by your administrator)'
    said = expected and (*expected[:2], f"{expected[2]} {rule}")
    assert (decision and (decision.outcome, decision.policy_id, decision.message)) == said


@pytest.mark.anyio
async def test_a_deny_ordered_behind_an_allow_still_refuses_the_call(
    fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _setup(fastapi_app, db_session)
    await _rule(db_session, "knowledge_*", "allow", "The knowledge base is open.", priority=10)
    await _rule(db_session, "knowledge_search", "deny", "Searching is closed this week.", priority=200)
    knowledge = _Knowledge(monkeypatch)
    model = _Model(monkeypatch, _call("knowledge_search", {"query": "launch"}), _say("I could not search."))

    r = await client.post("/v1/chat/completions", headers=_headers(**EVENTS), json={
        "model": ALIAS, "stream": True, "messages": [{"role": "user", "content": "When is the launch?"}],
    })
    assert knowledge.searches == [], "not run"
    assert "Searching is closed this week." in model.sent[1]["messages"][-1]["content"]
    [denied] = [e for e in _faden(r.text) if e.get("name") == "faden.tool_denied"]
    said = 'Searching is closed this week. (rule "knowledge_search", set by your administrator)'
    assert denied["value"]["message"] == said


@pytest.mark.anyio
async def test_an_ask_first_ordered_behind_an_allow_still_asks(
    fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _setup(fastapi_app, db_session)
    await _rule(db_session, "knowledge_*", "allow", "The knowledge base is open.", priority=10)
    await _rule(db_session, "knowledge_search", "approval_required", "Searching needs your OK.", priority=200)
    knowledge = _Knowledge(monkeypatch)
    _Model(monkeypatch, _call("knowledge_search", {"query": "launch"}), _say("Done."))

    ask = client.post("/v1/chat/completions", headers=_headers(**EVENTS), json={
        "model": ALIAS, "stream": True, "messages": [{"role": "user", "content": "When is the launch?"}],
    })
    r, answered = await asyncio.gather(ask, _approve_when_asked(client, True))
    assert answered == 200
    [asked] = [e for e in _faden(r.text) if e.get("name") == "faden.approval_required"]
    assert asked["value"]["message"] == _ASK_SAID and len(knowledge.searches) == 1
    assert asked["value"]["decidedBy"]["pattern"] == "knowledge_search", "the card names the rule (F12)"


async def _approve_when_asked(client: AsyncClient, approved: bool, token: str | None = None) -> int:
    for _ in range(200):
        if gov.approvals.waiting():
            approval_id = gov.approvals.waiting()[0]
            r = await client.post(f"/v1/approvals/{approval_id}", headers=_headers(token), json={"approved": approved})
            return r.status_code
        await asyncio.sleep(0.01)
    raise AssertionError("nobody asked")


@pytest.mark.anyio
@pytest.mark.parametrize("approved", [True, False], ids=["approved", "declined"])
async def test_a_tool_that_needs_approval_waits_for_the_user(
    approved: bool, fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _setup(fastapi_app, db_session)
    await _rule(db_session, "knowledge_search", "approval_required", "Searching needs your OK.")
    knowledge = _Knowledge(monkeypatch)
    model = _Model(monkeypatch, _call("knowledge_search", {"query": "launch"}), _say("Done."))

    ask = client.post("/v1/chat/completions", headers=_headers(**EVENTS), json={
        "model": ALIAS, "stream": True, "messages": [{"role": "user", "content": "When is the launch?"}],
    })
    r, answered = await asyncio.gather(ask, _approve_when_asked(client, approved))
    assert answered == 200
    [asked] = [e for e in _faden(r.text) if e.get("name") == "faden.approval_required"]
    assert asked["value"]["toolCallName"] == "knowledge_search" and asked["value"]["message"] == _ASK_SAID
    told = model.sent[1]["messages"][-1]["content"]
    if approved:
        assert len(knowledge.searches) == 1 and "handbook.pdf" in told
    else:
        assert knowledge.searches == [] and "The user declined." in told
    outcomes = [(d.outcome, d.tool_id) for d in await _decisions(db_session)]
    assert outcomes[0] == ("approved" if approved else "rejected", "knowledge_search")


@pytest.mark.anyio
async def test_only_the_user_who_waits_can_answer_and_a_client_that_cannot_ask_is_refused(
    fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _setup(fastapi_app, db_session)
    await _rule(db_session, "knowledge_search", "approval_required", "Searching needs your OK.")
    knowledge = _Knowledge(monkeypatch)
    model = _Model(monkeypatch, _call("knowledge_search", {"query": "launch"}), _say("Done."))
    r = await client.post("/v1/chat/completions", headers=_headers(), json={
        "model": ALIAS, "messages": [{"role": "user", "content": "When?"}],
    })
    assert r.status_code == 200 and knowledge.searches == []
    assert "could not be asked for here" in model.sent[1]["messages"][-1]["content"]

    waiting = asyncio.create_task(gov.approvals.wait(tenant_id="tenant-a", user_id="user-1", approval_id="a1", timeout=2))
    await asyncio.sleep(0)
    stranger = await client.post("/v1/approvals/a1", headers=_headers(_other_tenant_token()), json={"approved": True})
    assert stranger.status_code == 404
    assert (await client.post("/v1/approvals/a1", headers=_headers(), json={"approved": False})).status_code == 200
    assert await waiting == gov.Answer(approved=False)


# -- the policy read again before a call runs (39 F2) --------------------------------------------------


@pytest.mark.anyio
async def test_a_rule_turned_to_deny_while_the_user_was_asked_refuses_the_approved_call(
    fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _setup(fastapi_app, db_session)
    await _rule(db_session, "knowledge_search", "approval_required", "Searching needs your OK.")
    knowledge = _Knowledge(monkeypatch)
    model = _Model(monkeypatch, _call("knowledge_search", {"query": "launch"}), _say("I could not search."))

    async def deny_then_approve() -> int:
        while not gov.approvals.waiting():
            await asyncio.sleep(0.01)
        rule = (await db_session.execute(select(ToolRule))).scalar_one()
        rule.action, rule.message = "deny", "Searching is closed now."
        await db_session.flush()
        return await _approve_when_asked(client, True)

    ask = client.post("/v1/chat/completions", headers=_headers(**EVENTS), json={
        "model": ALIAS, "stream": True, "messages": [{"role": "user", "content": "When is the launch?"}],
    })
    r, answered = await asyncio.wait_for(asyncio.gather(ask, deny_then_approve()), 10)
    assert answered == 200 and knowledge.searches == [], "approved, then denied before it ran"
    changed = (
        "The tool policy changed before this call ran: Searching is closed now. "
        '(rule "knowledge_search", set by your administrator)'
    )
    assert changed in model.sent[1]["messages"][-1]["content"]
    [denied] = [e for e in _faden(r.text) if e.get("name") == "faden.tool_denied"]
    assert denied["value"]["message"] == changed
    assert {(d.outcome, d.message) for d in await _decisions(db_session)} == {
        ("approved", _ASK_SAID),
        ("block", 'Searching is closed now. (rule "knowledge_search", set by your administrator)'),
    }


# -- answers name their scope (38 §6; 39 F1, F6) ----------------------------------------------------


_TAKEN, _ONCE_ONLY, _SCOPE_REQUIRED = None, gov.Answered.ONCE_ONLY, gov.Answered.SCOPE_REQUIRED


@pytest.mark.parametrize(("once_only", "scope", "require_scope", "expected"), [
    # A read or write call the chat's mode asks about: any scope, or none.
    *[(False, scope, setting, _TAKEN) for scope in (None, "once", "chat", "always") for setting in (False, True)],
    # A destructive or unclassified call, or one a rule asks about: once only.
    (True, "once", False, _TAKEN), (True, "once", True, _TAKEN),
    (True, "chat", False, _ONCE_ONLY), (True, "chat", True, _ONCE_ONLY),
    (True, "always", False, _ONCE_ONLY), (True, "always", True, _ONCE_ONLY),
    (True, None, False, _TAKEN),  # an older client, while the setting is off
    (True, None, True, _SCOPE_REQUIRED),
])
def test_which_answers_the_gateway_takes(
    once_only: bool, scope: str | None, require_scope: bool, expected: gov.Answered | None,
) -> None:
    assert gov.refusal(once_only=once_only, approved=True, scope=scope, require_scope=require_scope) is expected
    assert gov.refusal(once_only=once_only, approved=False, scope=scope, require_scope=require_scope) is None, (
        "a no is always taken"
    )


async def _make(db: AsyncSession, kind: str) -> None:
    """``knowledge_search`` (a gateway tool: read) made to wait, as *kind*."""
    if kind == "rule":
        await _rule(db, "knowledge_search", "approval_required", "Searching needs your OK.")
    else:  # "annotations" without any: unclassified
        tool_class = "annotations" if kind == "unknown" else kind
        db.add(ToolClassification(tenant_id="tenant-a", tool_pattern="knowledge_search", tool_class=tool_class))
        await db.flush()


async def _post_answers(client: AsyncClient, *bodies: dict[str, Any]) -> list[httpx.Response]:
    """Once a call waits: post *bodies* to it in turn, until one is taken."""
    while not gov.approvals.waiting():
        await asyncio.sleep(0.01)
    approval_id = gov.approvals.waiting()[0]
    sent: list[httpx.Response] = []
    for body in bodies:
        sent.append(await client.post(f"/v1/approvals/{approval_id}", headers=_headers(), json=body))
        if sent[-1].status_code == 200:
            break
    return sent


@pytest.mark.anyio
@pytest.mark.parametrize("kind", ["write", "destructive", "unknown", "rule"])
async def test_a_waiting_call_takes_the_scopes_its_class_allows_and_the_scope_is_recorded(
    kind: str, fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    once_only = kind != "write"  # a write tool the chat's mode asks about takes any scope
    await _setup(fastapi_app, db_session)
    await _make(db_session, kind)
    knowledge = _Knowledge(monkeypatch)
    _Model(monkeypatch, _call("knowledge_search", {"query": "launch"}), _say("Done."))

    ask = client.post("/v1/chat/completions", headers=_headers(**EVENTS), json={
        "model": ALIAS, "stream": True, "messages": [{"role": "user", "content": "When?"}],
    })
    r, sent = await asyncio.wait_for(asyncio.gather(ask, _post_answers(
        client, {"approved": True, "scope": "always"}, {"approved": True, "scope": "once"},
    )), 10)
    if once_only:
        assert [s.status_code for s in sent] == [409, 200], "refused for always; the call waited on for once"
        assert sent[0].json()["error"]["code"] == "approval_once_only"
    else:
        assert [s.status_code for s in sent] == [200]
    assert len(knowledge.searches) == 1, r.text
    [approved] = [d for d in await _decisions(db_session) if d.outcome == "approved"]
    assert approved.answer_scope == ("once" if once_only else "always")


@pytest.mark.anyio
async def test_an_answer_carries_the_arguments_hash_into_the_decision_record(
    fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """sdk/51 8.10: the approval shows the call's arguments with their SHA-256, and the record keeps that hash.

    The gateway holds the call, so it hashes the text itself: a hash the answer carries is not what is recorded.
    A bad one is still refused, and the call waits on.
    """
    import hashlib  # noqa: PLC0415

    sent_by_the_model = json.dumps({"query": "launch"})
    expected = hashlib.sha256(sent_by_the_model.encode()).hexdigest()
    await _setup(fastapi_app, db_session)
    await _make(db_session, "write")
    _Knowledge(monkeypatch)
    _Model(monkeypatch, _call("knowledge_search", {"query": "launch"}), _say("Done."))

    ask = client.post("/v1/chat/completions", headers=_headers(**EVENTS), json={
        "model": ALIAS, "stream": True, "messages": [{"role": "user", "content": "When?"}],
    })
    r, sent = await asyncio.wait_for(asyncio.gather(ask, _post_answers(
        client, {"approved": True, "scope": "once", "arguments_sha256": "NOT-A-HASH"},
        {"approved": True, "scope": "once", "arguments_sha256": "c0ffee" + "0" * 58},
    )), 10)
    assert [s.status_code for s in sent] == [422, 200]
    [shown] = [e["value"] for e in _faden(r.text) if e.get("name") == "faden.approval_required"]
    assert (shown["arguments"], shown["argumentsSha256"]) == (sent_by_the_model, expected)
    assert "argumentsTruncated" not in shown
    [approved] = [d for d in await _decisions(db_session) if d.outcome == "approved"]
    assert approved.arguments_sha256 == expected, "the gateway's own hash, not the answer's"


def test_the_card_shows_the_persons_values_as_the_round_gives_them() -> None:
    """In tokenize mode the model sent tokens; the card, and the hash, are of the text the person's app gets."""
    import hashlib  # noqa: PLC0415

    from faden_gateway.services.gateway.service import _approval_arguments  # noqa: PLC0415

    call = {"id": "c1", "type": "function",
            "function": {"name": "send_mail", "arguments": '{"to": "[EMAIL_1]", "body": "Hi [PERSON_1]"}'}}
    text, digest = _approval_arguments(call, {"[EMAIL_1]": "ann@example.com", "[PERSON_1]": "Ann \"A\""})
    assert text == '{"to": "ann@example.com", "body": "Hi Ann \\"A\\""}'
    assert digest == hashlib.sha256(text.encode()).hexdigest()
    assert _approval_arguments(call, None)[0] == call["function"]["arguments"], "no PII policy: as the model sent it"


def test_long_arguments_are_cut_on_the_card_and_hashed_whole() -> None:
    long_text = json.dumps({"text": "x" * (gov.APPROVAL_ARGUMENTS_CHARS + 100)})
    event = gov.approval_event("a1", {"id": "c1"}, "write_doc", "OK?", 60, arguments=long_text,
                               arguments_sha256="d" * 64)["value"]
    assert len(event["arguments"]) == gov.APPROVAL_ARGUMENTS_CHARS and event["argumentsTruncated"] is True
    assert event["argumentsSha256"] == "d" * 64
    assert "arguments" not in gov.approval_event("a1", {"id": "c1"}, "x", "OK?", 60)["value"], "an older caller"


def test_a_repeated_answer_is_the_same_answer_whatever_hash_it_carries() -> None:
    first = gov.Answer(approved=True, scope="once", arguments_sha256="a" * 64)
    assert first == gov.Answer(approved=True, scope="once", arguments_sha256="b" * 64)
    assert first == gov.Answer(approved=True, scope="once")
    assert first != gov.Answer(approved=True, scope="chat", arguments_sha256="a" * 64)
    stored = gov._record(json.dumps({"tenant": "t", "user": "u", "approved": True, "scope": "once",
                                     "arguments_sha256": "a" * 64}))
    assert stored is not None and stored.answer.arguments_sha256 == "a" * 64


@pytest.mark.anyio
@pytest.mark.parametrize("require_scope", [False, True], ids=["setting-off", "setting-on"])
async def test_an_answer_without_a_scope_is_refused_only_with_the_setting_on(
    require_scope: bool, fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "approvals_require_answer_scope", require_scope)
    await _setup(fastapi_app, db_session)
    await _make(db_session, "destructive")
    knowledge = _Knowledge(monkeypatch)
    _Model(monkeypatch, _call("knowledge_search", {"query": "launch"}), _say("Done."))

    ask = client.post("/v1/chat/completions", headers=_headers(**EVENTS), json={
        "model": ALIAS, "stream": True, "messages": [{"role": "user", "content": "When?"}],
    })
    r, sent = await asyncio.wait_for(asyncio.gather(ask, _post_answers(
        client, {"approved": True}, {"approved": True, "scope": "once"},
    )), 10)
    if require_scope:
        assert [s.status_code for s in sent] == [409, 200]
        assert sent[0].json()["error"]["code"] == "approval_scope_required"
    else:
        assert [s.status_code for s in sent] == [200], "an older client's answer, as before"
    assert len(knowledge.searches) == 1, r.text


@pytest.mark.anyio
async def test_an_answer_on_another_worker_is_held_to_the_same_scope() -> None:
    server = FakeServer()
    waiting_worker, answering_worker = gov.Approvals(), gov.Approvals()
    redis = FakeRedis(server=server)
    waiting_worker.use(redis)
    answering_worker.use(FakeRedis(server=server))
    waiting = asyncio.create_task(waiting_worker.wait(
        tenant_id="tenant-a", user_id="user-1", approval_id="a1", timeout=5, once_only=True,
    ))
    for _ in range(500):
        if (await redis.pubsub_numsub("faden:approval:a1"))[0][1]:
            break
        await asyncio.sleep(0.01)

    async def answer(**kw: Any) -> gov.Answered:
        return await answering_worker.answer(
            tenant_id="tenant-a", user_id="user-1", approval_id="a1", approved=True, **kw,
        )

    assert await answer(scope="always") is gov.Answered.ONCE_ONLY
    assert await answer(scope=None, require_scope=True) is gov.Answered.SCOPE_REQUIRED
    assert await answer(scope="once") is gov.Answered.TAKEN
    assert await asyncio.wait_for(waiting, 5) == gov.Answer(approved=True, scope="once")


# -- an answer is heard at once and may come again (LiveCheck on rc16, 14 Nov) ------------------------------
#
# The lost decline: the device declined within milliseconds of seeing the call; the answer reached the other
# worker, which answered 200, but it was published before the waiting worker had subscribed, and nobody heard
# it. The gateway waited 300 s on a quiet stream.


def _two_workers(*, wake_ups_lost: bool = False) -> tuple[gov.Approvals, gov.Approvals, FakeRedis]:
    """A waiting and an answering worker on one Redis; *wake_ups_lost*: the answering one's publish reaches nobody."""
    server = FakeServer()
    waiting_worker, answering_worker = gov.Approvals(), gov.Approvals()
    redis, answering_redis = FakeRedis(server=server), FakeRedis(server=server)
    if wake_ups_lost:
        async def nobody_heard(*_: Any) -> int:
            return 0

        answering_redis.publish = nobody_heard  # type: ignore[method-assign]
    waiting_worker.use(redis)
    answering_worker.use(answering_redis)
    return waiting_worker, answering_worker, redis


def _answers(worker: gov.Approvals, approval_id: str = "a1") -> Any:
    async def answer(approved: bool, scope: str | None = None, user: str = "user-1") -> gov.Answered:
        return await worker.answer(
            tenant_id="tenant-a", user_id=user, approval_id=approval_id, approved=approved, scope=scope,
        )
    return answer


@pytest.mark.anyio
async def test_a_call_is_registered_and_subscribed_before_it_is_announced() -> None:
    waiting_worker, answering_worker, redis = _two_workers()
    pending = await waiting_worker.open(tenant_id="tenant-a", user_id="user-1", approval_id="a1", timeout=5)
    assert await redis.get("faden:approval:a1"), "any worker can tell whose call it is"
    assert (await redis.pubsub_numsub("faden:approval:a1"))[0][1] == 1, "listening before anyone is asked"
    # Declined on the other worker the moment the call is announced, as LiveCheck's device did.
    assert await _answers(answering_worker)(False) is gov.Answered.TAKEN
    assert await asyncio.wait_for(pending.answer(within=5), 2) == gov.Answer(approved=False)
    assert await pending.close() == gov.Answer(approved=False)


@pytest.mark.anyio
async def test_an_answer_whose_wake_up_reached_nobody_is_still_found() -> None:
    waiting_worker, answering_worker, _ = _two_workers(wake_ups_lost=True)
    pending = await waiting_worker.open(tenant_id="tenant-a", user_id="user-1", approval_id="a1", timeout=10)
    assert await _answers(answering_worker)(False) is gov.Answered.TAKEN
    assert await asyncio.wait_for(pending.answer(within=10), 3) == gov.Answer(approved=False), (
        "read from the store within a second, not left to wait 300 s"
    )
    await pending.close()


@pytest.mark.anyio
async def test_the_stream_waits_for_the_answer_before_it_asks_the_person(
    fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _setup(fastapi_app, db_session)
    await _rule(db_session, "knowledge_search", "approval_required", "Searching needs your OK.")
    _Knowledge(monkeypatch)
    _Model(monkeypatch, _call("knowledge_search", {"query": "launch"}), _say("Done."))
    waiting_when_asked: list[list[str]] = []
    event = gov.approval_event

    def asking(approval_id: str, *args: Any, **kwargs: Any) -> dict[str, Any]:
        waiting_when_asked.append(gov.approvals.waiting())
        return event(approval_id, *args, **kwargs)

    monkeypatch.setattr(gov, "approval_event", asking)
    ask = client.post("/v1/chat/completions", headers=_headers(**EVENTS), json={
        "model": ALIAS, "stream": True, "messages": [{"role": "user", "content": "When?"}],
    })
    r, answered = await asyncio.wait_for(asyncio.gather(ask, _approve_when_asked(client, False)), 10)
    assert answered == 200
    [asked] = [e for e in _faden(r.text) if e.get("name") == "faden.approval_required"]
    assert waiting_when_asked == [[asked["value"]["approvalId"]]]


@pytest.mark.anyio
@pytest.mark.parametrize("every", [0.05, 0], ids=["keep-alive", "off"])
async def test_while_the_person_decides_the_stream_carries_keep_alive_comments(
    every: float, fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "governance_approval_keepalive_s", every)
    await _setup(fastapi_app, db_session)
    await _rule(db_session, "knowledge_search", "approval_required", "Searching needs your OK.")
    knowledge = _Knowledge(monkeypatch)
    _Model(monkeypatch, _call("knowledge_search", {"query": "launch"}), _say("Done."))

    async def answer_after_a_while() -> int:
        while not gov.approvals.waiting():
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.4)
        return await _approve_when_asked(client, True)

    ask = client.post("/v1/chat/completions", headers=_headers(**EVENTS), json={
        "model": ALIAS, "stream": True, "messages": [{"role": "user", "content": "When?"}],
    })
    r, answered = await asyncio.wait_for(asyncio.gather(ask, answer_after_a_while()), 10)
    assert answered == 200 and len(knowledge.searches) == 1
    blocks = r.text.split("\n\n")
    asked = next(i for i, block in enumerate(blocks) if "faden.approval_required" in block)
    beats = [i for i, block in enumerate(blocks) if block == ": keep-alive"]
    ran = next(i for i, block in enumerate(blocks) if "TOOL_CALL_END" in block)
    if every:
        assert len(beats) >= 3 and all(asked < i < ran for i in beats), "after the question, while it waits"
    else:
        assert beats == []
    assert _text(r.text) == "Done.", "readers skip the comments"


async def _checked_stream(
    gate: asyncio.Event, said: str, check: Any,
) -> tuple[list[bytes], asyncio.Task[None]]:
    """``govern_sse`` over a round that says *said*, asks the person and waits at *gate*; what it let out."""
    async def stream() -> AsyncIterator[bytes]:
        yield f"data: {json.dumps({'choices': [{'delta': {'content': said}}]})}\n\n".encode()
        yield b'event: faden\ndata: {"type": "CUSTOM", "name": "faden.approval_required"}\n\n'
        yield gov.KEEPALIVE
        await gate.wait()  # the gateway waits for the person here
        yield b'data: {"choices": [{"delta": {"content": " Done."}, "finish_reason": "stop"}]}\n\n'
        yield b"data: [DONE]\n\n"

    async def on_block(verdict: gov.Verdict, text: str) -> AsyncIterator[bytes]:
        yield b"data: refused\n\n"

    out: list[bytes] = []

    async def read() -> None:
        async for piece in gov.govern_sse(stream(), window=200, check=check, on_block=on_block):
            out.append(piece)

    reading = asyncio.create_task(read())
    for _ in range(100):
        if len(out) >= 3 or reading.done():
            break
        await asyncio.sleep(0.01)
    return out, reading


@pytest.mark.anyio
async def test_an_output_check_lets_the_question_and_keep_alives_out_while_the_call_waits() -> None:
    checked: list[str] = []

    async def check(text: str) -> gov.Verdict | None:
        checked.append(text)
        return None

    gate = asyncio.Event()
    out, reading = await _checked_stream(gate, "Let me", check)
    assert [piece.split(b"\n")[0] for piece in out] == [
        b'data: {"choices": [{"delta": {"content": "Let me"}}]}', b"event: faden", b": keep-alive",
    ], "the text shorter than the window, checked, then the question: all out while it waits"
    assert checked == ["Let me"]
    gate.set()
    await asyncio.wait_for(reading, 5)
    assert out[-1] == b"data: [DONE]\n\n"


@pytest.mark.anyio
async def test_a_comment_goes_out_at_once_while_text_waits_for_its_check() -> None:
    gate = asyncio.Event()

    async def stream() -> AsyncIterator[bytes]:
        yield b'data: {"choices": [{"delta": {"content": "Let me"}}]}\n\n'
        yield gov.KEEPALIVE
        await gate.wait()
        yield b"data: [DONE]\n\n"

    async def check(text: str) -> gov.Verdict | None:
        return None

    async def on_block(verdict: gov.Verdict, text: str) -> AsyncIterator[bytes]:
        yield b""

    out: list[bytes] = []

    async def read() -> None:
        async for piece in gov.govern_sse(stream(), window=200, check=check, on_block=on_block):
            out.append(piece)

    reading = asyncio.create_task(read())
    for _ in range(100):
        if out:
            break
        await asyncio.sleep(0.01)
    assert out == [gov.KEEPALIVE], "the text waits for its window; the comment does not"
    gate.set()
    await asyncio.wait_for(reading, 5)
    assert out[1:] == [b'data: {"choices": [{"delta": {"content": "Let me"}}]}\n\n', b"data: [DONE]\n\n"]


@pytest.mark.anyio
async def test_text_refused_before_the_question_ends_the_stream_there() -> None:
    policy = _Policy(stages={gov.GovernanceStage.OUTPUT}, word="bluebird")

    async def check(text: str) -> gov.Verdict | None:
        return await gov.decide([policy], gov.GovernanceContext(
            stage=gov.GovernanceStage.OUTPUT, tenant_id="tenant-a", user_id="user-1", agent_id=None, session_id=None,
            request_id="r", text=text,
        ))

    out, reading = await _checked_stream(asyncio.Event(), "BLUEBIRD", check)
    await asyncio.wait_for(reading, 5)
    assert out == [b"data: refused\n\n"], "neither the text nor the question went out"


@pytest.mark.anyio
@pytest.mark.parametrize("workers", ["one", "two"])
async def test_the_same_answer_again_is_taken_as_the_first_and_another_is_refused(workers: str) -> None:
    if workers == "one":
        waiting_worker = answering_worker = gov.Approvals()
        redis = None
    else:
        waiting_worker, answering_worker, redis = _two_workers()
    pending = await waiting_worker.open(
        tenant_id="tenant-a", user_id="user-1", approval_id="a1", timeout=5, once_only=True,
    )
    answer, here = _answers(answering_worker), _answers(waiting_worker)
    assert await answer(False) is gov.Answered.TAKEN
    assert await answer(False) is gov.Answered.TAKEN, "a client's retry"
    assert await here(False) is gov.Answered.TAKEN, "the retry on the waiting worker"
    assert await answer(True, "once") is gov.Answered.ALREADY_ANSWERED, "the first answer stands"
    assert await answer(False, user="user-2") is gov.Answered.UNKNOWN, "nothing said to another person"
    assert await asyncio.wait_for(pending.answer(within=5), 3) == gov.Answer(approved=False)
    assert await pending.close() == gov.Answer(approved=False)
    assert await answer(False) is gov.Answered.TAKEN, "also once the call stopped waiting"
    assert await answer(True, "once") is gov.Answered.ALREADY_ANSWERED
    assert gov.approvals.waiting() == [] and waiting_worker.waiting() == []
    if redis is not None:
        assert 0 < await redis.ttl("faden:approval:a1:answer") <= gov.ANSWER_KEPT_S
        assert not await redis.exists("faden:approval:a1"), "nobody waits for it any more"


@pytest.mark.anyio
async def test_a_kept_answer_is_forgotten_after_its_time(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gov, "ANSWER_KEPT_S", 0.1)
    worker = gov.Approvals()
    pending = await worker.open(tenant_id="tenant-a", user_id="user-1", approval_id="a1", timeout=5)
    assert await _answers(worker)(False) is gov.Answered.TAKEN
    await pending.close()
    await asyncio.sleep(0.2)
    assert await _answers(worker)(False) is gov.Answered.UNKNOWN


@pytest.mark.anyio
@pytest.mark.parametrize("workers", ["one", "two"])
async def test_a_wait_that_ended_takes_no_answer(workers: str) -> None:
    if workers == "one":
        waiting_worker = answering_worker = gov.Approvals()
    else:
        waiting_worker, answering_worker, _ = _two_workers()
    pending = await waiting_worker.open(tenant_id="tenant-a", user_id="user-1", approval_id="a1", timeout=0.05)
    assert await pending.answer(within=5) is None and pending.expired
    assert await pending.close() is None
    assert await _answers(answering_worker)(False) is gov.Answered.UNKNOWN, "404, as before: it timed out"


@pytest.mark.anyio
async def test_an_answer_taken_as_the_wait_ends_still_counts() -> None:
    # Taken on the other worker, its wake-up lost, and the wait ends before it reads the store again.
    waiting_worker, answering_worker, _ = _two_workers(wake_ups_lost=True)
    pending = await waiting_worker.open(tenant_id="tenant-a", user_id="user-1", approval_id="a1", timeout=5)
    assert await _answers(answering_worker)(False) is gov.Answered.TAKEN
    assert await pending.close() == gov.Answer(approved=False)


@pytest.mark.anyio
async def test_a_decline_sent_twice_is_taken_once_and_answered_alike(
    fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _setup(fastapi_app, db_session)
    await _rule(db_session, "knowledge_search", "approval_required", "Searching needs your OK.")
    knowledge = _Knowledge(monkeypatch)
    model = _Model(monkeypatch, _call("knowledge_search", {"query": "launch"}), _say("I did not search."))

    async def answer_three_times() -> list[httpx.Response]:
        while not gov.approvals.waiting():
            await asyncio.sleep(0.01)
        url = f"/v1/approvals/{gov.approvals.waiting()[0]}"
        sent = [await client.post(url, headers=_headers(), json={"approved": False, "scope": None})]
        sent.append(await client.post(url, headers=_headers(), json={"approved": False, "scope": None}))
        sent.append(await client.post(url, headers=_headers(), json={"approved": True, "scope": "once"}))
        return sent

    ask = client.post("/v1/chat/completions", headers=_headers(**EVENTS), json={
        "model": ALIAS, "stream": True, "messages": [{"role": "user", "content": "When?"}],
    })
    r, sent = await asyncio.wait_for(asyncio.gather(ask, answer_three_times()), 10)
    assert [s.status_code for s in sent] == [200, 200, 409], r.text
    assert sent[1].json() == sent[0].json() and sent[0].json()["approved"] is False, "the retry, answered alike"
    assert sent[2].json()["error"]["code"] == "approval_already_answered"
    assert knowledge.searches == [] and "The user declined." in model.sent[1]["messages"][-1]["content"]
    assert [d.outcome for d in await _decisions(db_session)] == ["rejected"], "decided and recorded once"


# -- core's tool checks fail closed (38 §4.3; 39 F5) --------------------------------------------------


@pytest.mark.anyio
@pytest.mark.parametrize("failing", ["tool_rules", "tool_mode"])
async def test_a_core_tool_check_that_fails_stops_the_call_and_says_the_check_failed(
    failing: str, fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _setup(fastapi_app, db_session)
    await _rule(db_session, "nothing_*", "deny", "Not this.")  # with a rule, the tenant's rules are checked

    async def broken(self: Any, ctx: gov.GovernanceContext) -> gov.GovernanceDecision | None:
        raise RuntimeError("the check broke")

    monkeypatch.setattr(gov.ToolRuleCheck if failing == "tool_rules" else ToolModeCheck, "check", broken)
    knowledge = _Knowledge(monkeypatch)
    model = _Model(monkeypatch, _call("knowledge_search", {"query": "launch"}), _say("I could not search."))

    r = await client.post("/v1/chat/completions", headers=_headers(**EVENTS), json={
        "model": ALIAS, "stream": True, "messages": [{"role": "user", "content": "When is the launch?"}],
    })
    assert knowledge.searches == [], "a check that could not run is no yes"
    failed = "A check failed, so this tool call did not run. Try again shortly."
    told = model.sent[1]["messages"][-1]["content"]
    assert f"Tool 'knowledge_search' did not run: {failed}" in told and "not allowed" not in told
    [denied] = [e for e in _faden(r.text) if e.get("name") == "faden.tool_denied"]
    assert denied["value"]["message"] == failed
    [decision] = await _decisions(db_session)
    assert (decision.outcome, decision.category, decision.check) == ("block", gov.UNAVAILABLE, failing)


# -- errors, limits, the plugin -------------------------------------------------------------------


@pytest.mark.anyio
async def test_a_failed_turn_is_left_out_of_the_next_request(
    fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    sid = await _setup(fastapi_app, db_session)
    sent: list[dict[str, Any]] = []

    async def completion(self: LLMAdapter, **kwargs: Any) -> Any:
        sent.append(kwargs["payload"])
        if len(sent) == 1:
            raise ConnectionError("upstream down")
        return await original(self, **kwargs)

    model = _Model(monkeypatch, _say("Fine."))
    original = LLMAdapter.completion
    monkeypatch.setattr(LLMAdapter, "completion", completion)
    monkeypatch.setattr(settings, "retry_pre_first_token", 0)
    ask = {"model": ALIAS, "session_id": str(sid)}
    failed = await client.post("/v1/chat/completions", headers=_headers(),
                               json={**ask, "messages": [{"role": "user", "content": "First try"}]})
    assert failed.status_code == 502
    [first] = await _messages(db_session, sid)
    assert first.status == "failed"
    await client.post("/v1/chat/completions", headers=_headers(),
                      json={**ask, "messages": [{"role": "user", "content": "Second try"}]})
    users = [m["content"] for m in model.sent[0]["messages"] if m["role"] == "user"]
    assert users == ["Second try"]


@pytest.mark.anyio
async def test_a_rate_limit_says_when_to_retry_and_is_logged(
    fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _setup(fastapi_app, db_session)
    policy = await db_session.get(TenantLLMPolicy, "tenant-a")
    assert policy is not None
    policy.rpm_limit = 1
    await db_session.flush()
    _Model(monkeypatch, _say("One."), _say("Two."))
    # The caps count in the app's (fake) Redis, with their Lua script.
    body = {"model": ALIAS, "messages": [{"role": "user", "content": "hi"}]}
    assert (await client.post("/v1/chat/completions", headers=_headers(), json=body)).status_code == 200
    r = await client.post("/v1/chat/completions", headers=_headers(), json=body)
    assert r.status_code == 429
    assert r.json()["error"]["type"] == "rate_limit_error" and r.json()["error"]["code"] == "rate_limit_rpm"
    assert 1 <= int(r.headers["retry-after"]) <= 60
    codes = [row.error_code for row in (await db_session.execute(select(LLMGatewayRequestLog))).scalars()]
    assert "rate_limit_rpm" in codes, "a request refused early is logged too"


def test_the_enterprise_plugin_hands_over_its_checks() -> None:
    check = _Policy(stages={gov.GovernanceStage.INPUT}, word="x")

    class _Plugin:
        def register(self, registry: Any) -> None: ...

        def governance_checks(self) -> list[Any]:
            return [check]

    load_plugin(_Plugin())
    assert check in registry.governance_checks


@pytest.mark.anyio
async def test_the_most_restrictive_objection_wins_and_all_are_kept() -> None:
    class _Asks:
        name = "asks"
        stages = frozenset({gov.GovernanceStage.TOOL})
        output_window_chars = 0

        async def check(self, ctx: gov.GovernanceContext) -> gov.GovernanceDecision:
            return gov.GovernanceDecision(outcome="approval_required", policy_id="a", category="c", message="ask")

    class _Broken:
        name = "broken"
        stages = frozenset({gov.GovernanceStage.TOOL})
        output_window_chars = 0

        async def check(self, ctx: gov.GovernanceContext) -> None:
            raise RuntimeError("down")

    ctx = gov.GovernanceContext(stage=gov.GovernanceStage.TOOL, tenant_id="t", user_id="u", agent_id=None,
                                session_id=None, request_id="r", tool_id="x")
    rules = gov.ToolRuleCheck([gov.Rule(id="r1", name="n", pattern="x", action="deny", message="no", category="c")])
    verdict = await gov.decide([_Asks(), _Broken(), rules], ctx)
    assert verdict is not None and verdict.blocked and verdict.check == "tool_rules"
    assert [r["check"] for r in verdict.reasons] == ["tool_rules", "asks"]
    _Broken.fail_closed = True  # type: ignore[attr-defined]
    only_broken = await gov.decide([_Broken()], ctx)
    assert only_broken is not None and only_broken.blocked


@pytest.mark.anyio
async def test_a_request_refused_before_the_pipeline_is_logged_once(
    fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _setup(fastapi_app, db_session)
    _Model(monkeypatch, _say("ok"))
    bad = await client.post("/v1/chat/completions", headers=_headers(), json={"model": ALIAS, "messages": "nope"})
    unknown = await client.post("/v1/chat/completions", headers=_headers(), json={
        "model": "no-such-model", "messages": [{"role": "user", "content": "hi"}]})
    assert (bad.status_code, unknown.status_code) == (400, 404)
    rows = (await db_session.execute(select(LLMGatewayRequestLog))).scalars().all()
    assert sorted((r.status_code, r.error_code) for r in rows) == [
        (400, "validation_error"), (404, unknown.json()["error"]["code"])]
