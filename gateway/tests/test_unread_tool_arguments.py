"""A client tool call whose arguments the gateway cannot read as a JSON object (ASVS 5.0 V8.3.1).

The gateway's checks see such a call with no arguments (``{}``), so a rule or a policy that reads them has
no verdict. A client whose parser is more lenient may still find arguments in it. A client that reads no
events is not handed such a call; one that reads events is told to ask, with ``rule: true``. A call with no
arguments at all (``""``) is read as ``{}``, as before.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from faden_gateway.db.models.gateway import ProviderType
from faden_gateway.services.extensions import registry
from faden_gateway.services.gateway import governance as gov
from faden_gateway.services.gateway.llm_adapter import LLMAdapter
from faden_gateway.services.gateway.service import GatewayService, _arguments_unread, _tool_arguments
from tests.test_agent_routes import _Backend, _profile, backend  # noqa: F401 - backend: the fixture
from tests.test_client_tool_approvals import _fresh_rules, _marks  # noqa: F401 - the fixture
from tests.test_client_tools_without_events import (
    AGENT_ROUTE,
    NAMES,
    ROUTE_IDS,
    ROUTES,
    _agent,
    _as,
    _ask,
    _PageThirteen,
    _stream_calls,
    _tools,
)
from tests.test_gateway_knowledge_tools import _whole
from tests.test_gateway_pipeline_combined import ALIAS, _seed
from tests.test_governance import EVENTS, _data, _decisions, _faden, _headers, _rule

#: Page 13 is what a policy that reads the arguments asks about (``_PageThirteen``).
UNREAD = {
    "invalid-json": '{"page": 13',
    "raw-control-character": '{"page": 13, "note": "a\x01b"}',
    "json-array": '[{"page": 13}]',
    "huge-number": '{"page": 13, "id": ' + "1" * 5000 + "}",
}
#: Arguments that parsers read differently: the gateway's checks see page 1 or no number, a first-key or
#: lenient parser page 13.
TWO_WAYS = {
    "key-twice": '{"page": 13, "page": 1}',
    "nested-key-twice": '{"edit": {"page": 13, "page": 1}}',
    "nan": '{"page": NaN}',
    "infinity": '{"page": Infinity}',
    "minus-infinity": '{"page": -Infinity}',
    "key-twice-in-another-case": '{"page": 1, "Page": 13}',
    "nested-key-in-another-case": '{"edit": {"PAGE": 13, "page": 1}}',
    "number-too-large": '{"page": 13, "size": 1e999}',
    "negative-number-too-large": '{"page": 13, "size": -1e999}',
}
MESSAGE = "The gateway could not read this call's arguments, so it needs your approval."


def _raw_call(name: str, arguments: str, call_id: str = "call_1") -> dict[str, Any]:
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": arguments}}


class _RawCall:
    """A model that makes one call with *arguments* exactly as given, then (if asked again) says *after*."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, name: str, arguments: str, after: str = "Done.") -> None:
        self.sent: list[dict[str, Any]] = []
        model, rounds = self, [_raw_call(name, arguments), after]

        async def completion(self: LLMAdapter, **kwargs: Any) -> Any:
            model.sent.append(kwargs["payload"])
            answer = rounds.pop(0)
            if isinstance(answer, str):
                return _whole("say", answer)
            return _stream_calls([answer]) if kwargs.get("stream") else _whole("calls", [answer])

        monkeypatch.setattr(LLMAdapter, "completion", completion)


def _handed_names(r: Any, *, stream: bool) -> tuple[list[str], str | None]:
    """The names of the calls the client got, and how the answer ended."""
    if not stream:
        choice = r.json()["choices"][0]
        return [c["function"]["name"] for c in choice["message"].get("tool_calls") or []], choice["finish_reason"]
    names: dict[int, str] = {}
    finish = None
    for body in _data(r.text):
        for choice in body.get("choices") or [] if isinstance(body, dict) else []:
            for piece in (choice.get("delta") or {}).get("tool_calls") or []:
                names[piece["index"]] = names.get(piece["index"], "") + ((piece.get("function") or {}).get("name") or "")
            finish = choice.get("finish_reason") or finish
    return [n for _, n in sorted(names.items())], finish


@pytest.mark.parametrize("raw", [*UNREAD.values(), "null", "  ", "[" * 100_000 + "]" * 100_000],
                         ids=[*UNREAD, "null", "blank", "deep"])
def test_arguments_that_are_not_a_json_object_are_unread(raw: str) -> None:
    call = _raw_call("update_page", raw)
    assert _arguments_unread(call)
    assert _tool_arguments(call) == {}


@pytest.mark.parametrize("raw", TWO_WAYS.values(), ids=TWO_WAYS)
def test_arguments_that_parsers_read_differently_are_unread(raw: str) -> None:
    assert _arguments_unread(_raw_call("update_page", raw))


@pytest.mark.parametrize("raw", ['{"page": 13, "note": {"page": 1}}', '{"pages": [13, 13], "page": 1}',
                                 '{"page": 13, "size": 1.5e300}'],
                         ids=["same-key-at-two-depths", "same-value-twice", "large-number"])
def test_a_key_once_at_each_depth_is_read(raw: str) -> None:
    assert not _arguments_unread(_raw_call("update_page", raw))


@pytest.mark.parametrize("arguments", ["", None, "{}", '{"page": 3}', {"page": 3}],
                         ids=["empty", "none", "empty-object", "object", "parsed"])
def test_no_arguments_and_an_object_are_read(arguments: Any) -> None:
    call = {"id": "call_1", "type": "function", "function": {"name": "update_page", "arguments": arguments}}
    assert not _arguments_unread(call)
    assert not _arguments_unread({"id": "call_1", "type": "function", "function": {"name": "update_page"}})


@pytest.mark.anyio
@pytest.mark.parametrize(("as_sent", "stream"), ROUTES, ids=ROUTE_IDS)
@pytest.mark.parametrize("raw", [*UNREAD.values(), *TWO_WAYS.values()], ids=[*UNREAD, *TWO_WAYS])
async def test_a_client_without_events_is_not_handed_a_call_whose_arguments_are_unread(
    *, raw: str, as_sent: bool, stream: bool, fastapi_app: FastAPI, client: AsyncClient,
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, backend: _Backend,  # noqa: F811 - the fixture
) -> None:
    """A policy that reads the arguments asks about page 13; it saw none here, and the call stays back."""
    await _agent(fastapi_app, db_session, backend, as_sent=as_sent)
    monkeypatch.setattr(registry, "governance_checks", [*registry.governance_checks, _PageThirteen()])
    _RawCall(monkeypatch, "update_page", raw)
    r = await client.post(AGENT_ROUTE, json=_ask(_tools(*NAMES), stream=stream), headers=_as(mode="auto"))
    assert r.status_code == 200, r.text
    assert _handed_names(r, stream=stream) == ([], "stop")
    assert raw not in r.text


@pytest.mark.anyio
@pytest.mark.parametrize(("as_sent", "stream"), ROUTES, ids=ROUTE_IDS)
async def test_a_client_without_events_is_handed_a_call_with_no_arguments(
    *, as_sent: bool, stream: bool, fastapi_app: FastAPI, client: AsyncClient,
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, backend: _Backend,  # noqa: F811 - the fixture
) -> None:
    await _agent(fastapi_app, db_session, backend, as_sent=as_sent)
    monkeypatch.setattr(registry, "governance_checks", [*registry.governance_checks, _PageThirteen()])
    _RawCall(monkeypatch, "update_page", "")
    r = await client.post(AGENT_ROUTE, json=_ask(_tools(*NAMES), stream=stream), headers=_as(mode="auto"))
    assert r.status_code == 200, r.text
    assert _handed_names(r, stream=stream) == (["update_page"], "tool_calls")


@pytest.mark.anyio
@pytest.mark.parametrize("stream", [True, False], ids=["streamed", "whole"])
@pytest.mark.parametrize("raw", [*UNREAD.values(), *TWO_WAYS.values()], ids=[*UNREAD, *TWO_WAYS])
async def test_a_client_with_events_is_told_to_ask_about_a_call_whose_arguments_are_unread(
    *, raw: str, stream: bool, fastapi_app: FastAPI, client: AsyncClient,
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, backend: _Backend,  # noqa: F811 - the fixture
) -> None:
    """In auto a write runs unasked, and no check objects to ``{}``: the call is still marked, as a floor item."""
    await _agent(fastapi_app, db_session, backend)
    _RawCall(monkeypatch, "update_page", raw)
    r = await client.post(AGENT_ROUTE, json=_ask(_tools(*NAMES), stream=stream), headers=_as(mode="auto", events=True))
    assert r.status_code == 200, r.text
    events = _faden(r.text) if stream else r.json()["faden"]["events"]
    assert _marks(events) == [{
        "toolCallId": "call_1", "toolCallName": "update_page", "message": MESSAGE,
        "decisionId": None, "toolClass": "write", "rule": True,
    }]
    if stream:
        assert r.text.index("faden.approval_required") < r.text.index('"finish_reason": "tool_calls"')


@pytest.mark.anyio
@pytest.mark.parametrize("stream", [True, False], ids=["streamed", "whole"])
async def test_a_client_with_events_is_not_told_about_a_call_with_no_arguments(
    *, stream: bool, fastapi_app: FastAPI, client: AsyncClient,
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, backend: _Backend,  # noqa: F811 - the fixture
) -> None:
    await _agent(fastapi_app, db_session, backend)
    _RawCall(monkeypatch, "update_page", "")
    r = await client.post(AGENT_ROUTE, json=_ask(_tools(*NAMES), stream=stream), headers=_as(mode="auto", events=True))
    assert r.status_code == 200, r.text
    events = _faden(r.text) if stream else r.json()["faden"]["events"]
    assert _marks(events) == []


GRANT = uuid.UUID("00000000-0000-4000-8000-000000000001")


@pytest.mark.anyio
@pytest.mark.parametrize(("raw", "told"), [
    ('{"page": 3}', "faden.grant_used"), *((raw, "faden.approval_required") for raw in UNREAD.values()),
], ids=["read", *UNREAD])
async def test_a_grant_does_not_cover_a_call_whose_arguments_are_unread(
    *, raw: str, told: str, fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch, backend: _Backend,  # noqa: F811 - the fixture
) -> None:
    """A grant may cover a call by its place, which the gateway cannot read in such a call.

    In ask a write is asked about, and a grant may cover it (test_grants.py, on Postgres). Here a grant would
    cover every call.
    """
    covered: list[str] = []

    async def cover(self: GatewayService, req: Any, auth: Any, call: dict[str, Any], *_: Any, **__: Any) -> uuid.UUID:
        covered.append(call["function"]["arguments"])
        return GRANT

    monkeypatch.setattr(GatewayService, "_covered", cover)
    await _agent(fastapi_app, db_session, backend)
    _RawCall(monkeypatch, "update_page", raw)
    r = await client.post(AGENT_ROUTE, json=_ask(_tools(*NAMES), stream=True), headers=_as(mode="ask", events=True))
    assert r.status_code == 200, r.text
    events = _faden(r.text)
    assert [e["name"] for e in events if (e.get("value") or {}).get("toolCallId")] == [told]
    assert covered == ([raw] if told == "faden.grant_used" else [])
    if told == "faden.approval_required":
        # The tool mode asks, which is no floor item; a call the gateway cannot read is one.
        assert [(m["toolClass"], m["rule"]) for m in _marks(events)] == [("write", True)]


@pytest.mark.anyio
@pytest.mark.parametrize("checks", [True, False], ids=["tool-mode", "no-check"])
async def test_the_openai_route_with_events_marks_a_call_whose_arguments_are_unread(
    *, checks: bool, client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No rule reads the arguments here, nor any check at all (*checks* off): the client is still told."""
    if not checks:
        async def none(*_: Any, **__: Any) -> list[Any]:
            return []

        async def no_mode(*_: Any, **__: Any) -> None:
            return None

        monkeypatch.setattr(GatewayService, "_governance_checks", none)
        monkeypatch.setattr(GatewayService, "_resolve_tool_mode", no_mode)
    await _seed(db_session, provider=ProviderType.REMOTE_OPENAI, pii=None)
    _RawCall(monkeypatch, "update_page", UNREAD["raw-control-character"])
    r = await client.post("/v1/chat/completions", headers=_headers(**EVENTS), json={
        "model": ALIAS, "stream": True, "tools": _tools("update_page"),
        "messages": [{"role": "user", "content": "Page 13?"}],
    })
    assert r.status_code == 200, r.text
    assert [(m["toolCallName"], m["rule"]) for m in _marks(_faden(r.text))] == [("update_page", True)]


@pytest.mark.anyio
async def test_a_call_whose_arguments_are_unread_is_still_refused_where_the_mode_refuses_its_tool(
    *, fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
    backend: _Backend,  # noqa: F811 - the fixture
) -> None:
    """In read_only a write is refused: a call of it is refused, not asked about, whatever its arguments."""
    await _agent(fastapi_app, db_session, backend)
    _RawCall(monkeypatch, "update_page", UNREAD["invalid-json"])
    r = await client.post(AGENT_ROUTE, json=_ask(_tools(*NAMES), stream=True), headers=_as(mode="read_only", events=True))
    assert r.status_code == 200, r.text
    assert [e["name"] for e in _faden(r.text) if (e.get("value") or {}).get("toolCallId")] == ["faden.tool_denied"]


@pytest.mark.anyio
async def test_a_rule_that_asks_about_the_tool_is_recorded_and_its_call_is_asked_about_as_a_floor_item(
    *, fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
    backend: _Backend,  # noqa: F811 - the fixture
) -> None:
    await _agent(fastapi_app, db_session, backend)
    await _rule(db_session, "update_page", "approval_required", "Page changes need your OK.")
    _RawCall(monkeypatch, "update_page", UNREAD["json-array"])
    r = await client.post(AGENT_ROUTE, json=_ask(_tools(*NAMES), stream=True), headers=_as(mode="auto", events=True))
    assert r.status_code == 200, r.text
    [mark] = _marks(_faden(r.text))
    # The reason names the rule (F12).
    said = 'Page changes need your OK. (rule "update_page", set by your administrator)'
    assert (mark["message"], mark["rule"], mark["decisionId"] is not None) == (said, True, True)


class _NeedsAPage:
    """A policy, as EE would register one, that refuses a call that names no page; a tool is offered unseen."""

    name = "needs_a_page"
    stages = frozenset({gov.GovernanceStage.TOOL})
    output_window_chars = 0

    async def check(self, ctx: gov.GovernanceContext) -> gov.GovernanceDecision | None:
        if ctx.arguments is None or "page" in ctx.arguments:
            return None
        return gov.GovernanceDecision(outcome="block", policy_id="p-page", category="review", message="Name a page.")


@pytest.mark.anyio
async def test_a_policys_refusal_of_a_call_whose_arguments_are_unread_is_recorded_for_a_client_without_events(
    *, fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
    backend: _Backend,  # noqa: F811 - the fixture
) -> None:
    await _agent(fastapi_app, db_session, backend)
    monkeypatch.setattr(registry, "governance_checks", [*registry.governance_checks, _NeedsAPage()])
    _RawCall(monkeypatch, "update_page", UNREAD["invalid-json"])
    r = await client.post(AGENT_ROUTE, json=_ask(_tools(*NAMES), stream=False), headers=_as(mode="auto"))
    assert r.status_code == 200, r.text
    assert _handed_names(r, stream=False) == ([], "stop")
    [decision] = await _decisions(db_session)
    assert (decision.stage, decision.tool_id, decision.outcome) == ("tool", "update_page", "block")
