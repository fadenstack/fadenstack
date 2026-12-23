"""The start of a chat request stays the same from one turn to the next.

vLLM reuses its KV cache only for an identical token prefix. Three things
moved the prefix every turn (chat plan, Phase 1): a date stamp to the minute
as the first message, memory facts newest first, and the turn's skills before
the history. A changed first line cost 2 to 3 times the time to the first
token at 4k and 10k tokens of history on qwen-chat (2026-09-25).
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any

import httpx
import litellm
import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from faden_gateway.db.models.gateway import ProviderType
from faden_gateway.services.gateway import llm_adapter
from faden_gateway.services.gateway.context_assembler import ContextAssembler
from faden_gateway.services.gateway.llm_adapter import (
    CompletionResult,
    LLMAdapter,
    _leading_systems_as_one,
    _system_first,
)
from faden_gateway.services.gateway.service import GatewayService
from faden_gateway.services.gateway.skills_client import ResolvedSkill, SkillResolveResult, SkillsClient
from faden_gateway.services.registry import service_registry
from faden_gateway.settings import settings
from tests.test_gateway_pipeline_combined import ALIAS, _model_answers, _Observability, _seed, _session, _token
from tests.test_llm_adapter_direct import _event, _stream

REFUSED = "Conversation roles must alternate user/assistant/user/assistant/..."
SERVICE_TOKEN = "service-token"

# ── The date ─────────────────────────────────────────────────────


def test_the_first_line_is_the_date_without_the_time() -> None:
    """The minute changed the first line of every request a minute apart."""
    payload = GatewayService._inject_datetime_context(  # noqa: SLF001
        {"messages": [{"role": "user", "content": "hi"}]},
    )
    first = payload["messages"][0]
    assert first["role"] == "system"
    assert re.fullmatch(r"Current date: \w+day, \w+ \d{2}, \d{4}\.", first["content"])


# ── Memory facts ─────────────────────────────────────────────────


class _Facts:
    """The session DAO's facts, newest first per scope, as SQL returns them."""

    def __init__(self, by_scope: dict[str, list[str]]) -> None:
        self.by_scope = by_scope

    async def list_active_facts(self, *, scope: Any, **_: Any) -> list[Any]:
        return [SimpleNamespace(id=uuid.uuid4(), key=key) for key in self.by_scope.get(scope.value, [])]


@pytest.mark.anyio
async def test_facts_keep_their_order_when_one_is_added() -> None:
    """User, project, session; each scope by key, not newest first."""
    before = _Facts({"user": ["name", "city"], "project": ["repo"], "session": ["topic", "goal"]})
    after = _Facts({"user": ["age", "name", "city"], "project": ["repo"], "session": ["topic", "goal"]})

    async def keys(dao: _Facts) -> list[str]:
        assembler = ContextAssembler(dao=dao)  # type: ignore[arg-type]
        facts = await assembler._collect_facts(  # noqa: SLF001
            tenant_id="t", user_id="u", session_id=uuid.uuid4(), project_id=uuid.uuid4(),
        )
        return [fact.key for fact in facts]

    assert await keys(before) == ["city", "name", "repo", "goal", "topic"]
    assert await keys(after) == ["age", "city", "name", "repo", "goal", "topic"]


# ── Skills ───────────────────────────────────────────────────────


@pytest.fixture(autouse=True)
def _skills_off_after() -> Any:
    """The registry is global: a test that switches skills on switches them off."""
    yield
    service_registry.configure("skills", enabled=False, url=None)


def _skilled(monkeypatch: pytest.MonkeyPatch) -> None:
    service_registry.configure("skills", enabled=True, url="http://skills.local")
    monkeypatch.setattr(settings, "skills_service_token", SERVICE_TOKEN)

    async def resolve(self: SkillsClient, **_: Any) -> SkillResolveResult:
        return SkillResolveResult(skills=[ResolvedSkill(
            skill_id="s1", name="Terse", slug="terse", version=1, body_markdown="Answer in five words.",
            priority=1, score=1,
        )])

    async def record(self: SkillsClient, **_: Any) -> None: ...

    monkeypatch.setattr(SkillsClient, "resolve_skills", resolve)
    monkeypatch.setattr(SkillsClient, "record_usage", record)


CONVERSATION = [
    {"role": "system", "content": "You are helpful."},
    {"role": "user", "content": "first question"},
    {"role": "assistant", "content": "first answer"},
    {"role": "user", "content": "second question"},
]


def _label(message: dict[str, Any]) -> str:
    """A message's role; SKILL for a skill's system message, user+SKILL for a question it opens."""
    content = message.get("content")
    if isinstance(content, str):
        return "SKILL" if "ACTIVE SKILL" in content else message["role"]
    first = content[0].get("text", "") if isinstance(content, list) and content else ""
    return f"{message['role']}+SKILL" if "ACTIVE SKILL" in first else message["role"]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("position", "expected"),
    [
        # date, system, history, the question opened by the skill
        ("user", ["system", "system", "user", "assistant", "user+SKILL"]),
        # date, system, history, the skill, the question
        ("tail", ["system", "system", "user", "assistant", "SKILL", "user"]),
        # date, system, the skill, history, the question
        ("prefix", ["system", "system", "SKILL", "user", "assistant", "user"]),
    ],
)
async def test_a_skill_goes_into_the_question_unless_set_otherwise(
    position: str, expected: list[str],
    fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In the prefix, a skill resolved for one turn moved everything after it."""
    await _seed(db_session, provider=ProviderType.VLLM, pii=None)
    fastapi_app.state.gateway_observability = _Observability()
    _skilled(monkeypatch)
    monkeypatch.setattr(settings, "session_skills_position", position)
    sent: list[dict[str, Any]] = []
    _model_answers(monkeypatch, "ok", sent)

    r = await client.post("/v1/chat/completions", headers={"Authorization": f"Bearer {_token()}"}, json={
        "model": ALIAS, "messages": CONVERSATION,
    })
    assert r.status_code == 200
    assert [_label(m) for m in sent[0]["messages"]] == expected


def test_the_default_puts_a_turns_skills_into_its_question() -> None:
    assert settings.session_skills_position == "user"


@pytest.mark.anyio
async def test_a_turn_with_other_skills_keeps_the_start_of_the_prompt(
    fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On a template that takes one system message, first, a turn's skills went into it.

    Each turn with other skills then changed the start of the prompt, and vLLM computed the whole
    conversation again: 2.0 s instead of 0.6 s to the first token at 4k tokens of history (the 27B).
    """
    await _seed(db_session, provider=ProviderType.VLLM, pii=None)
    fastapi_app.state.gateway_observability = _Observability()
    service_registry.configure("skills", enabled=True, url="http://skills.local")
    monkeypatch.setattr(settings, "skills_service_token", SERVICE_TOKEN)
    bodies = iter(["Answer in five words.", "Answer in French."])

    async def resolve(self: SkillsClient, **_: Any) -> SkillResolveResult:
        body = next(bodies)
        return SkillResolveResult(skills=[ResolvedSkill(
            skill_id=body, name=body, slug="s", version=1, body_markdown=body, priority=1, score=1,
        )])

    async def record(self: SkillsClient, **_: Any) -> None: ...

    monkeypatch.setattr(SkillsClient, "resolve_skills", resolve)
    monkeypatch.setattr(SkillsClient, "record_usage", record)
    sent: list[dict[str, Any]] = []
    _model_answers(monkeypatch, "ok", sent)

    turns = [CONVERSATION[:2], [*CONVERSATION[:2], {"role": "assistant", "content": "ok"}, CONVERSATION[3]]]
    for messages in turns:
        r = await client.post("/v1/chat/completions", headers={"Authorization": f"Bearer {_token()}"}, json={
            "model": ALIAS, "messages": messages,
        })
        assert r.status_code == 200
    # As the adapter sends them to such a template: the system messages as one, first.
    first, second = (_system_first(s["messages"]) or s["messages"] for s in sent)
    assert first[0] == second[0]
    assert "ACTIVE SKILL" not in first[0]["content"]
    assert "Answer in five words." in first[-1]["content"][0]["text"]
    assert "Answer in French." in second[-1]["content"][0]["text"]
    assert second[-1]["content"][1] == {"type": "text", "text": "second question"}


# ── A template that takes one system message, first ─────────────


LATE_SYSTEM = [
    {"role": "system", "content": "date"},
    {"role": "user", "content": "q1"},
    {"role": "assistant", "content": "a1"},
    {"role": "system", "content": "skill"},
    {"role": "user", "content": "q2"},
]
UP_FRONT = ["date\n\nskill", "q1", "a1", "q2"]
#: The date and the PII note, both before the history: nothing is "late".
TWO_LEADING = [
    {"role": "system", "content": "date"},
    {"role": "system", "content": "pii"},
    {"role": "user", "content": "q1"},
]


def _contents(request: httpx.Request) -> list[str]:
    return [m["content"] for m in json.loads(request.content)["messages"]]


def _refusing_engine(seen: list[httpx.Request], *, refusal: str = REFUSED, status: int = 400) -> httpx.AsyncClient:
    """A vLLM whose template takes one system message, first (Qwen 3.5 and later); behind Ray Serve, a 500."""

    async def body() -> AsyncIterator[bytes]:
        yield _event({"content": "ok"})
        yield b"data: [DONE]\n\n"

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        roles = [m["role"] for m in json.loads(request.content)["messages"]]
        if "system" in roles[1:]:
            return httpx.Response(status, json={"object": "error", "message": refusal})
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body())

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


@pytest.fixture
def fresh_memory(monkeypatch: pytest.MonkeyPatch) -> None:
    """No model is remembered as refusing, before or after the test."""
    monkeypatch.setattr(llm_adapter, "_SYSTEM_FIRST", set())


@pytest.mark.anyio
@pytest.mark.usefixtures("fresh_memory")
async def test_a_refused_stream_goes_again_with_system_messages_up_front() -> None:
    """Refused before a byte went out: the client sees the answer, not the 400."""
    seen: list[httpx.Request] = []
    payload = {"model": "qwen", "messages": LATE_SYSTEM}
    async with _refusing_engine(seen) as http:
        out = await _stream(LLMAdapter(http_client=http), payload=payload)
        assert b"ok" in b"".join(out)
        assert len(seen) == 2
        assert _contents(seen[1]) == UP_FRONT

        # Remembered: the next request is sent up front at once.
        await _stream(LLMAdapter(http_client=http), payload=payload)
    assert len(seen) == 3
    assert _contents(seen[2]) == UP_FRONT


@pytest.mark.anyio
@pytest.mark.usefixtures("fresh_memory")
async def test_two_system_messages_before_the_history_go_as_one_at_once() -> None:
    """Qwen3.8, 2026-09-30: "System message must be at the beginning." with none after the history.

    Sent as one from the start, the request is never refused: no second
    attempt, and nothing remembered for the model.
    """
    seen: list[httpx.Request] = []
    refusal = "System message must be at the beginning."
    async with _refusing_engine(seen, refusal=refusal) as http:
        out = await _stream(LLMAdapter(http_client=http), payload={"model": "qwen3.8", "messages": TWO_LEADING})
    assert b"ok" in b"".join(out)
    assert [_contents(request) for request in seen] == [["date\n\npii", "q1"]]
    assert "qwen3.8" not in llm_adapter._SYSTEM_FIRST  # noqa: SLF001 - nothing remembered


@pytest.mark.anyio
@pytest.mark.usefixtures("fresh_memory")
async def test_a_leading_run_goes_as_one_and_a_late_system_message_still_goes_again() -> None:
    """The run before the history is one from the start; a turn's skill after it keeps its place until refused."""
    seen: list[httpx.Request] = []
    messages = [{"role": "system", "content": "date"}, {"role": "system", "content": "pii"}, *LATE_SYSTEM[1:]]
    refusal = "System message must be at the beginning."
    async with _refusing_engine(seen, refusal=refusal, status=500) as http:
        out = await _stream(LLMAdapter(http_client=http), payload={"model": "qwen3.8", "messages": messages})
    assert b"ok" in b"".join(out)
    assert [_contents(request) for request in seen] == [
        ["date\n\npii", "q1", "a1", "skill", "q2"],
        ["date\n\npii\n\nskill", "q1", "a1", "q2"],
    ]


def test_a_leading_run_with_more_than_text_is_left_as_it_is() -> None:
    marked = [
        {"role": "system", "content": [{"type": "text", "text": "date", "cache_control": {"type": "ephemeral"}}]},
        {"role": "system", "content": "pii"},
        {"role": "user", "content": "q"},
    ]
    named = [{"role": "system", "content": "date", "name": "clock"}, {"role": "system", "content": "pii"}]
    assert _leading_systems_as_one(marked) is marked
    assert _leading_systems_as_one(named) is named
    assert _leading_systems_as_one(TWO_LEADING) == [
        {"role": "system", "content": "date\n\npii"}, {"role": "user", "content": "q1"},
    ]
    assert _leading_systems_as_one(LATE_SYSTEM) is LATE_SYSTEM, "one system message first: left as it is"


@pytest.mark.anyio
@pytest.mark.usefixtures("fresh_memory")
async def test_a_template_refusal_behind_ray_serve_goes_again_too() -> None:
    """Under Ray Serve, vLLM 0.31 answers the template's refusal with 500 (the release server, 2026-10-19)."""
    seen: list[httpx.Request] = []
    refusal = "System message must be at the beginning."
    async with _refusing_engine(seen, refusal=refusal, status=500) as http:
        out = await _stream(LLMAdapter(http_client=http), payload={"model": "qwen3.8", "messages": LATE_SYSTEM})
    assert b"ok" in b"".join(out)
    assert [_contents(request) for request in seen] == [[m["content"] for m in LATE_SYSTEM], UP_FRONT]


@pytest.mark.anyio
@pytest.mark.usefixtures("fresh_memory")
async def test_a_template_refusal_after_a_long_traceback_goes_again() -> None:
    """Ray Serve's 500 starts with a traceback; the template's words come after 2000 characters (.22, 2026-10-19)."""
    seen: list[httpx.Request] = []
    refusal = "Traceback (most recent call last):\n" + "  File \"x.py\", line 1, in f\n" * 120 + (
        "vllm.exceptions.VLLMValidationError: System message must be at the beginning."
    )
    async with _refusing_engine(seen, refusal=refusal, status=500) as http:
        out = await _stream(LLMAdapter(http_client=http), payload={"model": "qwen3.8", "messages": LATE_SYSTEM})
    assert len(refusal) > 2000
    assert b"ok" in b"".join(out)
    assert len(seen) == 2


@pytest.mark.anyio
@pytest.mark.usefixtures("fresh_memory")
async def test_any_other_500_is_not_sent_again() -> None:
    seen: list[httpx.Request] = []
    async with _refusing_engine(seen, refusal="CUDA out of memory", status=500) as http:
        await _stream(LLMAdapter(http_client=http), payload={"model": "qwen", "messages": LATE_SYSTEM})
    assert len(seen) == 1


@pytest.mark.anyio
@pytest.mark.usefixtures("fresh_memory")
@pytest.mark.parametrize("stream", [False, True], ids=["whole", "streamed"])
async def test_a_template_refusal_as_litellms_internal_error_goes_again(
    stream: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Through LiteLLM the 500 is an InternalServerError; it goes again up front, whole or streamed."""
    sent: list[list[str]] = []

    async def chunks() -> AsyncIterator[Any]:
        for _ in ():
            yield _

    async def acompletion(**kwargs: Any) -> Any:
        contents = [m["content"] for m in kwargs["messages"]]
        sent.append(contents)
        if contents != UP_FRONT:
            raise litellm.exceptions.InternalServerError(
                message="OpenAIException - System message must be at the beginning.", model="qwen",
                llm_provider="openai",
            )
        if kwargs["stream"]:
            return chunks()
        return SimpleNamespace(model_dump=lambda: {"choices": [{"message": {"content": "ok"}}]})

    monkeypatch.setattr(litellm, "acompletion", acompletion)
    result = await LLMAdapter().completion(
        provider_type=ProviderType.REMOTE_OPENAI, base_url="http://api.local/v1", api_key_encrypted=None,
        litellm_provider=None, litellm_model=None, extra_params=None,
        payload={"model": "qwen", "messages": LATE_SYSTEM}, stream=stream,
    )
    if stream:
        assert not isinstance(result, CompletionResult)
        out = [piece async for piece in result]  # type: ignore[union-attr]
        assert b"error" not in b"".join(out)
    else:
        assert isinstance(result, CompletionResult) and result.status_code == 200
    assert sent == [[m["content"] for m in LATE_SYSTEM], UP_FRONT]


def test_one_system_message_first_is_left_as_it_is() -> None:
    assert _system_first([{"role": "system", "content": "date"}, {"role": "user", "content": "q"}]) is None
    assert _system_first([{"role": "user", "content": "q"}]) is None


def test_a_system_message_in_parts_is_merged_by_its_text() -> None:
    merged = _system_first([
        {"role": "system", "content": "date"},
        {"role": "system", "content": [{"type": "text", "text": "skill"}]},
        {"role": "user", "content": "q"},
    ])
    assert merged == [{"role": "system", "content": "date\n\nskill"}, {"role": "user", "content": "q"}]


@pytest.mark.anyio
@pytest.mark.usefixtures("fresh_memory")
async def test_any_other_400_is_not_sent_again() -> None:
    """Only a template's refusal is worth a second request."""
    seen: list[httpx.Request] = []
    async with _refusing_engine(seen, refusal="max_tokens is too large") as http:
        out = await _stream(LLMAdapter(http_client=http), payload={"model": "qwen", "messages": LATE_SYSTEM})
    assert len(seen) == 1
    assert b"upstream 400" in b"".join(out)


@pytest.mark.anyio
@pytest.mark.usefixtures("fresh_memory")
async def test_a_refused_whole_answer_goes_again_up_front(monkeypatch: pytest.MonkeyPatch) -> None:
    """The same through LiteLLM, for an answer that is not streamed."""
    sent: list[list[str]] = []

    async def acompletion(**kwargs: Any) -> Any:
        contents = [m["content"] for m in kwargs["messages"]]
        sent.append(contents)
        if contents != UP_FRONT:
            raise litellm.exceptions.BadRequestError(message=REFUSED, model="qwen", llm_provider="openai")
        return SimpleNamespace(model_dump=lambda: {"choices": [{"message": {"content": "ok"}}]})

    monkeypatch.setattr(litellm, "acompletion", acompletion)
    result = await LLMAdapter().completion(
        provider_type=ProviderType.REMOTE_OPENAI, base_url="http://api.local/v1", api_key_encrypted=None,
        litellm_provider=None, litellm_model=None, extra_params=None,
        payload={"model": "qwen", "messages": LATE_SYSTEM}, stream=False,
    )
    assert isinstance(result, CompletionResult)
    assert result.status_code == 200
    assert sent == [[m["content"] for m in LATE_SYSTEM], UP_FRONT]


# ── A chat's reply is capped when the request sets no cap ────────


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("with_session", "asked", "sent"),
    [
        (True, None, 4096),  # the chat page: capped
        (True, 200, 200),  # a chat that set its own: kept
        (False, None, None),  # the API without a session: OpenAI's meaning
    ],
)
async def test_a_chat_reply_is_capped_unless_it_sets_its_own(
    with_session: bool, asked: int | None, sent: int | None,
    fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A looping model ran one chat reply to 31,136 tokens in 212 s."""
    await _seed(db_session, provider=ProviderType.VLLM, pii=None)
    fastapi_app.state.gateway_observability = _Observability()
    sent_payloads: list[dict[str, Any]] = []
    _model_answers(monkeypatch, "ok", sent_payloads)
    body: dict[str, Any] = {"model": ALIAS, "messages": [{"role": "user", "content": "hi"}]}
    if with_session:
        body["session_id"] = str(await _session(db_session))
    if asked is not None:
        body["max_tokens"] = asked

    r = await client.post("/v1/chat/completions", headers={"Authorization": f"Bearer {_token()}"}, json=body)
    assert r.status_code == 200
    assert sent_payloads[0].get("max_tokens") == sent
