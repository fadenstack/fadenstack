"""Limits on a chat request's fields (``request_fields``): in the check itself, where a request leaves, and
on the chat and agent routes.

Two halves of one rule. A field past its limit gets a 400 here. Every form that works today goes on as it
came, long texts with many paths included.
"""

from __future__ import annotations

import copy
import json
import time
from typing import Any

import httpx
import litellm
import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from faden_gateway.db.models.gateway import LLMGatewayRequestLog, ProviderType
from faden_gateway.services.gateway import request_fields
from faden_gateway.services.gateway.errors import GatewayError
from faden_gateway.services.gateway.llm_adapter import LLMAdapter
from faden_gateway.settings import settings
from tests.test_agent_routes import URL as AGENT_URL
from tests.test_agent_routes import _chat as _agent_chat
from tests.test_agent_routes import _headers as _agent_headers
from tests.test_agent_routes import backend  # noqa: F401 - the fixture the agent route needs
from tests.test_gateway_pipeline_combined import ALIAS, _Observability, _seed, _token

#: One path over the limit by itself: 600 parts of two characters come to 720,000.
LONG = "/a" * 600
#: One run of blanks over the limit by itself: 3,200 squared is 10,240,000.
BLANK_RUN = " " * 3_200
#: A path as a deep folder has it.
SHORT = "/srv/projects/alpha/src/main.py"
ASK = {"role": "user", "content": "Say hi"}
CALL = {"id": "c1", "type": "function", "function": {"name": "add", "arguments": '{"a": 1}'}}
TOOL = {"type": "function", "function": {
    "name": "add", "description": "Adds", "parameters": {"type": "object", "properties": {"a": {"type": "integer"}}},
}}
NAMED = {"type": "function", "function": {"name": "add"}}


def _request(*messages: Any, **fields: Any) -> dict[str, Any]:
    return {"messages": list(messages) or [ASK], **fields}


def _schema(schema: Any) -> dict[str, Any]:
    return {"type": "json_schema", "json_schema": {"name": "answer", "schema": schema}}


def _refusal(request: dict[str, Any], **limits: Any) -> GatewayError:
    with pytest.raises(GatewayError) as refused:
        request_fields.check(request, **limits)
    assert (refused.value.status_code, refused.value.code) == (400, "field_not_accepted")
    assert refused.value.message.startswith(f"{refused.value.param}: ")
    assert "/a/a" not in refused.value.message, "the text is not quoted"
    return refused.value


# -- how much the paths of a text come to ----------------------------------------------------------


@pytest.mark.parametrize(("text", "much"), [
    ("", 0), ("no path", 0), ("/one", 0), ("and/or", 0), ("a/b/c", 2 * 4), ("/a/b", 2 * 4), ("/a/b /c/d", 2 * 8),
    ("//a//b", 0), ("/ä-1/b_2", 2 * 8), ("http://x.example/a/b", 2 * 4), ("/a/b\n/c/d/e", 2 * 4 + 3 * 6),
    # Every character above ASCII counts inside a path, whatever writing it is in.
    ("/á/b́", 2 * 6), ("/́/́", 2 * 4), ("/‿/‿", 2 * 4), ("/数据/文件", 2 * 6),
])
def test_a_path_comes_to_its_parts_times_its_characters(text: str, much: int) -> None:
    assert request_fields.paths(text) == much


@pytest.mark.parametrize(("text", "much"), [
    ("", 0), ("plaintext", 0), ("a b", 1), ("a  b", 4), ("a   b\td", 9 + 1), ("\n\n\n", 9),
    ("a  b", 4), ("   /x/y   ", 9 + 9),
])
def test_a_run_of_blanks_comes_to_its_length_squared(text: str, much: int) -> None:
    assert request_fields.blanks(text) == much


def test_reading_a_text_takes_as_long_as_it_is() -> None:
    """The check reads 2 MB of the worst shapes it must bound, paths and blanks, in well under a second."""
    texts = ["/a" * 1_000_000, "/" * 2_000_000, "a" * 1_999_990 + "/b/c", "/" + "a" * 2_000_000, "/a." * 666_000,
             " " * 2_000_000, " a" * 1_000_000, "\n" * 2_000_000, " /a/b " * 300_000]
    started = time.perf_counter()
    for text in texts:
        request_fields.paths(text)
        request_fields.blanks(text)
    assert time.perf_counter() - started < 5


def test_a_deep_schema_is_read_to_its_end() -> None:
    deep: Any = {"type": LONG}
    for _ in range(5_000):
        deep = {"properties": deep}
    assert _refusal(_request(response_format=_schema(deep))).param == "response_format"


# -- what is refused -------------------------------------------------------------------------------


@pytest.mark.parametrize(("field", "value"), [
    ("logit_bias", {LONG: 1}),
    ("response_format", _schema({"type": LONG})),
    ("response_format", _schema({"type": ["string", LONG]})),
    ("response_format", _schema({"$ref": f"#{LONG}"})),
    ("response_format", _schema({"properties": {"a": {"format": LONG}}})),
    ("response_format", {"type": LONG}),
    ("tools", [{"type": "function", "function": {"name": "add", "parameters": {"type": LONG}}}]),
    ("tools", [{"type": "function", "function": {"name": LONG}}]),
    ("tool_choice", {"type": "function", "function": {"name": LONG}}),
    ("temperature", LONG), ("seed", LONG), ("n", [LONG]), ("max_tokens", LONG), ("user", {"a": LONG}),
    ("stop", [LONG]), ("reasoning_effort", LONG), ("chat_template_kwargs", {LONG: True}),
])
def test_a_field_with_too_long_a_path_is_refused_by_its_name(field: str, value: Any) -> None:
    assert _refusal(_request(**{field: value})).param == field


def test_many_short_paths_count_together() -> None:
    """Each alone is nothing: 6,000 paths of five parts are over the limit, 1,000 are not."""
    request_fields.check(_request(response_format=_schema({"enum": [SHORT] * 1_000})))
    assert _refusal(_request(response_format=_schema({"enum": [SHORT] * 6_000}))).param == "response_format"
    assert _refusal(_request(logit_bias={f"{SHORT}/{n}": 1 for n in range(6_000)})).param == "logit_bias"


@pytest.mark.parametrize("value", [
    "/á" * 600,  # a letter with a separate combining accent on each part
    "/́" * 600,   # the combining accent alone
    "/‿" * 600,   # a connector punctuation mark
    "/数据" * 600,       # another writing
])
def test_a_field_full_of_marks_above_ascii_is_refused_by_its_name(value: str) -> None:
    """Characters above ASCII count as part of a path, so a field written in them is held to the same limit."""
    assert request_fields.paths(value) > request_fields.PATHS_MAX
    assert _refusal(_request(logit_bias={value: 1})).param == "logit_bias"


def test_a_normal_request_with_paths_in_other_writing_passes() -> None:
    """A few real paths in accented or non-Latin writing, in a tool's description, stay well under the limit."""
    desc = "Siehe /straße/café/müller und /数据/文件/路径 sowie /αβγ/δεζ/ηθι."
    request = _request(
        {"role": "user", "content": "Lies /数据/文件 und fasse es zusammen."},
        tools=[{"type": "function", "function": {
            "name": "read", "description": desc, "parameters": {"type": "object"}}}],
        tool_choice="auto",
    )
    before = copy.deepcopy(request)
    request_fields.check(request, logit_bias_max=request_fields.LOGIT_BIAS_MAX)
    assert request == before


@pytest.mark.parametrize(("field", "value"), [
    ("logit_bias", {BLANK_RUN: 1}),
    ("response_format", _schema({"$ref": f"#{BLANK_RUN}"})),
    ("response_format", _schema({"type": BLANK_RUN.replace(" ", "\n")})),
    ("tools", [{"type": "function", "function": {"name": "add", "parameters": {"description": BLANK_RUN}}}]),
    ("stop", [BLANK_RUN]), ("user", BLANK_RUN),
], ids=["logit_bias", "schema-ref", "schema-type-newlines", "tool-description", "stop", "user"])
def test_a_field_with_long_runs_of_blanks_is_refused_by_its_name(field: str, value: Any) -> None:
    assert _refusal(_request(**{field: value})).param == field


def test_long_runs_of_blanks_count_together_across_a_field() -> None:
    """Many runs just under 3,200 add up: a schema with 20 blank runs of 1,000 is over 10,000,000."""
    request_fields.check(_request(response_format=_schema({"enum": [" " * 1_000]})))
    assert _refusal(_request(response_format=_schema({"enum": [" " * 1_000] * 20}))).param == "response_format"


def test_a_long_blank_run_in_an_unfit_message_and_in_a_misfit_request_is_refused() -> None:
    assert _refusal(_request(ASK, {"role": "user", "content": f"x{BLANK_RUN}", "name": None})).param == "messages"
    together = _request({"role": "user", "content": f"x{BLANK_RUN}"}, tools=[TOOL], tool_choice="required")
    together["tools"] = []
    assert _refusal(together).param == "tools"


@pytest.mark.parametrize("message", [
    {"role": LONG, "content": "x"},
    {"role": "user", "content": "x", "name": LONG},
    {"role": "tool", "content": "x", "tool_call_id": LONG},
    {"role": "user", "content": [{"type": LONG, "text": "x"}]},
    {"role": "assistant", "content": None, "tool_calls": [{**CALL, "id": LONG}]},
    {"role": "assistant", "content": None, "tool_calls": [{**CALL, "type": LONG}]},
    {"role": "assistant", "content": None, "tool_calls": [{**CALL, "function": {"name": LONG, "arguments": "{}"}}]},
], ids=["role", "name", "tool_call_id", "part-type", "call-id", "call-type", "call-name"])
def test_the_names_in_a_message_are_fields_too(message: dict[str, Any]) -> None:
    assert _refusal(_request(ASK, message)).param == "messages"


#: Messages whose form is not a chat message's.
UNFIT = {
    "no-role": {"content": "{}"},
    "role-a-number": {"role": 1, "content": "{}"},
    "name-null": {"role": "user", "content": "{}", "name": None},
    "content-a-number": {"role": "user", "content": 5, "note": "{}"},
    "content-missing": {"role": "user", "note": "{}"},
    "parts-of-text": {"role": "user", "content": ["{}"]},
    "unknown-role-unknown-part": {"role": "critic", "content": [{"type": "note", "text": "{}"}]},
    "call-without-type": {"role": "assistant", "content": "{}", "tool_calls": [{"id": "c", "function": {}}]},
    "call-arguments-an-object": {"role": "assistant", "content": "{}", "tool_calls": [
        {**CALL, "function": {"name": "add", "arguments": {"a": 1}}}]},
    "calls-a-text": {"role": "assistant", "content": "{}", "tool_calls": "x"},
    "reasoning-a-list": {"role": "assistant", "content": "{}", "reasoning": ["x"]},
    "tools-in-it": {"role": "developer", "content": "{}", "tools": ["x"]},
    "a-text": "{}",
}


def _with(value: Any, text: str) -> Any:
    """*value* with *text* where it says ``{}``."""
    if isinstance(value, str):
        return value.replace("{}", text)
    if isinstance(value, list):
        return [_with(item, text) for item in value]
    return {key: _with(item, text) for key, item in value.items()} if isinstance(value, dict) else value


@pytest.mark.parametrize("form", UNFIT)
def test_a_message_without_the_form_of_one_is_refused_only_with_long_paths(form: str) -> None:
    """Short, it goes on: the model server says what is wrong with it, as before."""
    request_fields.check(_request(ASK, _with(UNFIT[form], SHORT)))

    refused = _refusal(_request(ASK, _with(UNFIT[form], LONG)))
    assert refused.param == "messages" and "does not have the form" in refused.message


@pytest.mark.parametrize(("fields", "named"), [
    ({"tool_choice": "auto"}, "tool_choice"),
    ({"tool_choice": NAMED}, "tool_choice"),
    ({"tool_choice": "sometimes", "tools": [TOOL]}, "tool_choice"),
    ({"tool_choice": {"type": "function", "function": {"name": "other"}}, "tools": [TOOL]}, "tool_choice"),
    ({"tool_choice": 1, "tools": [TOOL]}, "tool_choice"),
    ({"tool_choice": "required", "tools": [{"type": "function"}]}, "tools"),
    ({"tools": []}, "tools"),
    ({"response_format": {"type": "yaml"}}, "response_format"),
    ({"response_format": "json"}, "response_format"),
    ({"response_format": {"type": "json_schema"}}, "response_format"),
], ids=["auto", "named", "unknown-choice", "no-such-tool", "a-number", "no-function", "no-tools", "unknown-format",
        "format-a-text", "no-schema"])
def test_fields_that_do_not_go_together_are_refused_only_with_long_paths(fields: dict[str, Any], named: str) -> None:
    """Fields that do not go together are refused only when the whole text is over a limit."""
    question = {"role": "user", "content": f"Look at {LONG}"}
    request_fields.check(_request(**fields))
    request_fields.check(_request({"role": "user", "content": SHORT}, **fields))

    refused = _refusal(_request(question, **fields))
    assert refused.param == named and "does not have the form of a chat request" in refused.message


def test_logit_bias_has_a_most_number_of_entries_where_the_server_says_one() -> None:
    most = {str(token): 1 for token in range(request_fields.LOGIT_BIAS_MAX)}
    request_fields.check(_request(logit_bias=most), logit_bias_max=request_fields.LOGIT_BIAS_MAX)
    request_fields.check(_request(logit_bias={**most, "x": 1}))

    refused = _refusal(_request(logit_bias={**most, "x": 1}), logit_bias_max=request_fields.LOGIT_BIAS_MAX)
    assert refused.param == "logit_bias" and "at most 1024 tokens" in refused.message


# -- what goes on as it came -----------------------------------------------------------------------

PICTURE = {"type": "image_url", "image_url": {"url": "data:image/png;base64," + "iVBORw0KGgo/" * 100_000}}
#: A long text with more paths than any field may hold.
PATHS = "\n".join([LONG, *(f"/srv/data/{n}/a.txt" for n in range(50_000))])
GOOD = {
    "a-question": {},
    "numbers-as-text": {"temperature": "0.7", "max_tokens": "4", "seed": 5.0, "top_p": "1"},
    "nulls": dict.fromkeys(("temperature", "stop", "logit_bias", "tools", "tool_choice", "response_format", "n")),
    "the-others": {"stop": ["x", "/a/b"], "logit_bias": {"100": -5}, "user": "me", "seed": 1, "n": 2},
    "paths-in-the-question": {"messages": [{"role": "user", "content": PATHS}]},
    "paths-in-parts": {"messages": [{"role": "user", "content": [{"type": "text", "text": PATHS}]}]},
    "a-picture": {"messages": [{"role": "user", "content": [{"type": "text", "text": "What is it?"}, PICTURE]}]},
    "a-tool-round": {"messages": [
        ASK, {"role": "assistant", "content": None, "tool_calls": [CALL]},
        {"role": "tool", "tool_call_id": "c1", "content": PATHS},
    ], "tools": [TOOL]},
    "a-tool-round-without-content": {"messages": [
        ASK, {"role": "assistant", "tool_calls": [{**CALL, "function": {"name": "add", "arguments": PATHS}}]},
        {"role": "tool", "tool_call_id": "c1", "name": "add", "content": [{"type": "text", "text": PATHS}]},
    ], "tools": [TOOL], "tool_choice": "auto"},
    "the-openai-librarys-own-message": {"messages": [ASK, {
        "role": "assistant", "content": PATHS, "refusal": None, "annotations": [], "audio": None,
        "function_call": None, "tool_calls": None,
    }, ASK]},
    "reasoning-sent-back": {"messages": [ASK, {"role": "assistant", "content": "x", "reasoning_content": PATHS}, ASK]},
    "system-and-developer": {"messages": [
        {"role": "system", "content": PATHS}, {"role": "developer", "content": [{"type": "text", "text": PATHS}]}, ASK,
    ]},
    "tools-none": {"messages": [{"role": "user", "content": PATHS}], "tools": [TOOL], "tool_choice": "none"},
    "choice-none-without-tools": {"messages": [{"role": "user", "content": PATHS}], "tool_choice": "none"},
    "tools-required": {"messages": [{"role": "user", "content": PATHS}], "tools": [TOOL], "tool_choice": "required"},
    "a-named-tool": {"messages": [{"role": "user", "content": PATHS}], "tools": [TOOL], "tool_choice": NAMED},
    "a-tools-long-description": {"tools": [{"type": "function", "function": {
        **TOOL["function"], "description": "\n".join(f"/srv/data/{n}/a.txt" for n in range(3_000)),  # type: ignore[dict-item]
    }}]},
    "a-format": {"messages": [{"role": "user", "content": PATHS}], "response_format": {"type": "json_object"}},
    "a-schema": {"messages": [{"role": "user", "content": PATHS}], "response_format": _schema({
        "type": "object", "properties": {"p": {"$ref": "#/$defs/Person"}},
        "$defs": {"Person": {"type": "object", "properties": {"n": {"type": "string", "pattern": "^/[a-z]+/[a-z]+$"}}}},
    })},
    "normal-whitespace": {"messages": [{"role": "user", "content": "\n".join(
        "    " + f"value_{n} = compute({n})" for n in range(5_000)
    )}]},
}


@pytest.mark.parametrize("form", GOOD)
def test_a_form_that_works_today_passes_unchanged(form: str) -> None:
    request = _request(**GOOD[form])
    before = copy.deepcopy(request)
    request_fields.check(request, logit_bias_max=request_fields.LOGIT_BIAS_MAX)
    assert request == before


# -- where a request leaves ------------------------------------------------------------------------

ANSWER = {
    "id": "c", "object": "chat.completion", "created": 1, "model": "qwen",
    "choices": [{"index": 0, "message": {"role": "assistant", "content": "hi"}, "finish_reason": "stop"}],
    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
}


@pytest.fixture
def asked(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """What LiteLLM was asked to send."""
    sent: list[dict[str, Any]] = []

    async def acompletion(**kwargs: Any) -> Any:
        sent.append(kwargs)
        if kwargs.get("stream"):
            async def chunks() -> Any:
                yield litellm.ModelResponse(stream=True, choices=[{"index": 0, "delta": {"content": "hi"}}])
            return chunks()
        return litellm.ModelResponse(**copy.deepcopy(ANSWER))

    monkeypatch.setattr(litellm, "acompletion", acompletion)
    return sent


def _call(provider: ProviderType, *, stream: bool = False, **fields: Any) -> dict[str, Any]:
    return {
        "provider_type": provider, "base_url": "http://model.local:8000", "api_key_encrypted": None,
        "litellm_provider": None, "litellm_model": "qwen", "extra_params": None, "stream": stream,
        "payload": {"model": "qwen", **_request(**fields)},
    }


@pytest.mark.anyio
@pytest.mark.parametrize("stream", [False, True], ids=["whole", "streamed"])
@pytest.mark.parametrize("provider", [ProviderType.VLLM, ProviderType.REMOTE_OPENAI, ProviderType.REMOTE_CUSTOM])
async def test_a_request_is_checked_before_it_leaves(
    provider: ProviderType, stream: bool, asked: list[dict[str, Any]],
) -> None:
    """Refused before a stream starts, so the caller still gets a 400."""
    with pytest.raises(GatewayError) as refused:
        await LLMAdapter().completion(**_call(provider, stream=stream, logit_bias={LONG: 1}))
    assert (refused.value.status_code, refused.value.param) == (400, "logit_bias")
    assert asked == []


@pytest.mark.anyio
async def test_a_stream_that_skips_litellm_is_checked_too() -> None:
    sent: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, text="data: [DONE]\n\n")

    async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as http:
        with pytest.raises(GatewayError):
            await LLMAdapter(http).completion(**_call(ProviderType.VLLM, stream=True, seed=LONG))
        assert sent == []
        stream: Any = await LLMAdapter(http).completion(**_call(ProviderType.VLLM, stream=True, seed="5"))
        assert [chunk async for chunk in stream] and len(sent) == 1


@pytest.mark.anyio
async def test_the_number_of_logit_bias_entries_is_a_rule_for_our_own_engines_only(asked: list[dict[str, Any]]) -> None:
    many = {str(token): 1 for token in range(request_fields.LOGIT_BIAS_MAX + 1)}
    with pytest.raises(GatewayError):
        await LLMAdapter().completion(**_call(ProviderType.VLLM, logit_bias=many))
    await LLMAdapter().completion(**_call(ProviderType.REMOTE_OPENAI, logit_bias=many))
    assert len(asked) == 1


# -- the routes ------------------------------------------------------------------------------------

#: One of each kind: a field, a schema, a message, and fields that do not go together.
REFUSED: dict[str, tuple[dict[str, Any], str]] = {
    "field": ({"logit_bias": {LONG: 1}}, "logit_bias"),
    "schema": ({"response_format": _schema({"type": LONG})}, "response_format"),
    "message": ({"messages": [{"role": "user", "content": LONG, "name": None}]}, "messages"),
    "blanks": ({"logit_bias": {BLANK_RUN: 1}}, "logit_bias"),
    "blank-message": ({"messages": [{"role": "user", "content": BLANK_RUN, "name": None}]}, "messages"),
    "together": ({"messages": [{"role": "user", "content": LONG}], "tools": [TOOL],
                  "tool_choice": {"type": "function", "function": {"name": "other"}}}, "tool_choice"),
}


@pytest.mark.anyio
@pytest.mark.parametrize("stream", [False, True], ids=["whole", "streamed"])
@pytest.mark.parametrize("kind", REFUSED)
async def test_the_chat_route_answers_400_and_asks_nobody(
    kind: str, stream: bool, fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession,
    asked: list[dict[str, Any]],
) -> None:
    await _seed(db_session, provider=ProviderType.VLLM, pii=None)
    fastapi_app.state.gateway_observability = _Observability()
    fields, named = REFUSED[kind]

    r = await client.post("/v1/chat/completions", headers={"Authorization": f"Bearer {_token()}"},
                          json={"model": ALIAS, "stream": stream, **_request(**fields)})

    assert r.status_code == 400, r.text
    error = r.json()["error"]
    assert (error["code"], error["param"], error["type"]) == ("field_not_accepted", named, "invalid_request_error")
    assert "/a/a" not in r.text
    assert asked == [], "refused before the first try, and not tried again"

    rows = (await db_session.execute(select(LLMGatewayRequestLog))).scalars().all()
    assert [(row.status_code, row.error_code) for row in rows] == [(400, "field_not_accepted")]
    kept = " ".join(str(getattr(row, column.key)) for row in rows for column in row.__table__.columns)
    assert "/a/a" not in kept, "the request log does not keep the text"


@pytest.mark.anyio
@pytest.mark.parametrize("stream", [False, True], ids=["whole", "streamed"])
@pytest.mark.parametrize("kind", ["field", "schema", "message"])
async def test_the_agent_route_says_the_same_and_asks_nobody(
    kind: str, stream: bool, client: AsyncClient, db_session: AsyncSession, backend: Any,  # noqa: F811
    asked: list[dict[str, Any]],
) -> None:
    """Streamed, the agent's tools run between rounds: the stream has begun, so its error event says it."""
    await _seed(db_session, provider=ProviderType.REMOTE_OPENAI, pii=None)
    fields, named = REFUSED[kind]

    r = await client.post(AGENT_URL, headers=_agent_headers(), json=_agent_chat(stream=stream, **fields))

    assert r.status_code == (200 if stream else 400), r.text
    body = json.loads(r.text.partition("data: ")[2].partition("\n")[0]) if stream else r.json()
    assert (body["error"]["code"], body["error"]["param"]) == ("field_not_accepted", named)
    assert "/a/a" not in r.text
    assert asked == []


@pytest.mark.anyio
async def test_answers_asked_for_one_by_one_are_refused_as_one(
    fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession, asked: list[dict[str, Any]],
) -> None:
    """A model whose runtime marks its answers: the gateway asks for several of them one by one."""
    await _seed(db_session, provider=ProviderType.VLLM, pii=None, node_metadata={
        "watermark": {"algorithm": "gumbel", "key_version": 2, "context_width": 4},
    })
    fastapi_app.state.gateway_observability = _Observability()

    r = await client.post("/v1/chat/completions", headers={"Authorization": f"Bearer {_token()}"},
                          json={"model": ALIAS, **_request(n=3, logit_bias={LONG: 1})})

    assert (r.status_code, r.json()["error"]["code"]) == (400, "field_not_accepted"), r.text
    assert asked == []


@pytest.mark.anyio
@pytest.mark.parametrize("stream", [False, True], ids=["whole", "streamed"])
async def test_a_chat_about_many_paths_reaches_the_model(
    stream: bool, fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession, asked: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "vllm_direct_stream", False)  # through LiteLLM, where the test listens
    await _seed(db_session, provider=ProviderType.VLLM, pii=None)
    fastapi_app.state.gateway_observability = _Observability()

    r = await client.post("/v1/chat/completions", headers={"Authorization": f"Bearer {_token()}"}, json={
        "model": ALIAS, "stream": stream, **_request({"role": "user", "content": PATHS}, temperature="0.2"),
    })

    assert r.status_code == 200, r.text
    assert '"error"' not in r.text
    assert asked[0]["messages"][-1]["content"] == PATHS
