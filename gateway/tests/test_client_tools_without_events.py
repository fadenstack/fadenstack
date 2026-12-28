"""An agent's client that reads no events, and the tools it defines.

The client runs its own tools. A client that reads the gateway's events (``X-Faden-Events``, as the
SDKs do) is told which calls to ask about (test_client_tool_approvals.py). A client that reads none
cannot be told, so it is offered only those of its tools that run without asking: not one the chat's
tool mode, the agent's author or a rule asks about (ASVS 5.0 V8.3.1).
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from faden_gateway.db.models.gateway import ProviderType
from faden_gateway.services.extensions import registry
from faden_gateway.services.gateway import governance as gov
from faden_gateway.services.gateway.llm_adapter import LLMAdapter
from tests.test_agent_routes import _agent_token, _Backend, _profile, backend  # noqa: F401
from tests.test_client_tool_approvals import _AskingPolicy, _fresh_rules, _marks  # noqa: F401
from tests.test_gateway_knowledge_tools import _call, _chunk, _Model, _say, _tool_names, _whole
from tests.test_gateway_pipeline_combined import ALIAS, _seed
from tests.test_governance import EVENTS, _data, _faden, _headers, _rule

AGENT_ROUTE = "/v1/agents/eplan-assistant/chat/completions"
CONTRACT = (
    {"name": "read_page", "risk": "read"},
    {"name": "update_page", "risk": "write"},
    {"name": "delete_page", "risk": "destructive"},
)
#: In the contract's order. A tool an agent with a contract does not name is held back (agents.py).
NAMES = ("read_page", "update_page", "delete_page")
#: The client's own; the gateway may add its own tools next to them (current_time).
CLIENTS = frozenset({*NAMES, "web_search", "convert_time", "find_tool"})


def _offered(payload: dict[str, Any]) -> list[str]:
    """The client's tools the model was offered, in their order."""
    return [n for n in _tool_names(payload) if n in CLIENTS]


def _tools(*names: str) -> list[dict[str, Any]]:
    return [{"type": "function", "function": {"name": n, "parameters": {"type": "object"}}} for n in names]


async def _agent(
    fastapi_app: FastAPI, db: AsyncSession, backend: _Backend, contract: tuple[dict[str, str], ...] = CONTRACT,  # noqa: F811
    *, as_sent: bool = False, **profile: Any,
) -> None:
    """*as_sent*: a model server the gateway offers no tools of its own, so its answer goes to the client as sent."""
    if as_sent:
        await _seed(db, provider=ProviderType.VLLM, pii=None, node_metadata=None)
    else:
        await _seed(db, provider=ProviderType.REMOTE_OPENAI, pii=None)
    backend.put(_profile(host_tool_contract=contract, **profile))
    fastapi_app.state.agent_directory.invalidate()


def _ask(tools: list[dict[str, Any]], *, stream: bool = False, **extra: Any) -> dict[str, Any]:
    return {"model": "x", "stream": stream, "tools": tools, "messages": [{"role": "user", "content": "Page 3?"}],
            **extra}


def _as(*, mode: str | None = None, events: bool = False) -> dict[str, str]:
    headers = {"Authorization": f"Bearer {_agent_token()}"}
    if mode:
        headers["X-Faden-Tool-Mode"] = mode
    return {**headers, **(EVENTS if events else {})}


@pytest.mark.anyio
@pytest.mark.parametrize("stream", [False, True], ids=["whole", "streamed"])
async def test_a_client_without_events_in_ask_is_offered_only_the_tools_that_run_unasked(
    *, stream: bool, fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch, backend: _Backend,  # noqa: F811 - the fixture
) -> None:
    """Ask: write and destructive tools ask, so a client that cannot be told is not offered them."""
    await _agent(fastapi_app, db_session, backend)
    model = _Model(monkeypatch, _say("Page 3 reads fine."))
    choice = {"type": "function", "function": {"name": "delete_page"}}
    r = await client.post(AGENT_ROUTE, json=_ask(_tools(*NAMES), stream=stream, tool_choice=choice), headers=_as())
    assert r.status_code == 200, r.text
    assert _offered(model.sent[0]) == ["read_page"]
    assert "tool_choice" not in model.sent[0], "a choice of a tool not offered goes too"


@pytest.mark.anyio
async def test_a_client_without_events_in_auto_is_offered_its_read_and_write_tools(
    *, fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
    backend: _Backend,  # noqa: F811 - the fixture
) -> None:
    await _agent(fastapi_app, db_session, backend)
    model = _Model(monkeypatch, _say("Done."))
    r = await client.post(AGENT_ROUTE, json=_ask(_tools(*NAMES)), headers=_as(mode="auto"))
    assert r.status_code == 200, r.text
    assert _offered(model.sent[0]) == ["read_page", "update_page"]


@pytest.mark.anyio
async def test_a_client_without_events_gets_no_tools_when_every_one_asks(
    *, fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
    backend: _Backend,  # noqa: F811 - the fixture
) -> None:
    await _agent(fastapi_app, db_session, backend)
    model = _Model(monkeypatch, _say("I cannot change pages here."))
    r = await client.post(
        AGENT_ROUTE, json=_ask(_tools("update_page", "delete_page")),
        headers=_as(),
    )
    assert r.status_code == 200, r.text
    assert _offered(model.sent[0]) == []


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["ask", "auto"])
async def test_an_agent_without_a_contract_offers_a_client_without_events_no_unclassified_tool(
    *, mode: str, fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch, backend: _Backend,  # noqa: F811 - the fixture
) -> None:
    """Without a contract a tool is unclassified, and asks in every mode up to Auto; the SDK's tool search is read."""
    await _agent(fastapi_app, db_session, backend, ())
    model = _Model(monkeypatch, _say("14:30 is 08:30 in New York."))
    r = await client.post(AGENT_ROUTE, json=_ask(_tools("convert_time", "find_tool")), headers=_as(mode=mode))
    assert r.status_code == 200, r.text
    assert _offered(model.sent[0]) == ["find_tool"]


@pytest.mark.anyio
async def test_a_client_with_events_is_offered_every_tool_and_told_which_calls_to_ask_about(
    *, fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
    backend: _Backend,  # noqa: F811 - the fixture
) -> None:
    await _agent(fastapi_app, db_session, backend)
    model = _Model(monkeypatch, _call("update_page", {"page": 3}))
    r = await client.post(AGENT_ROUTE, json=_ask(_tools(*NAMES), stream=True), headers=_as(events=True))
    assert r.status_code == 200, r.text
    assert _offered(model.sent[0]) == list(NAMES)
    [mark] = _marks(_faden(r.text))
    assert (mark["toolCallName"], mark["toolClass"]) == ("update_page", "write")


@pytest.mark.anyio
@pytest.mark.parametrize(("contract", "mode", "offered"), [
    ({"name": "read_page", "risk": "read", "approval": "always"}, "auto", []),
    ({"name": "read_page", "risk": "read", "approval": "ask"}, "auto", []),
    ({"name": "read_page", "risk": "write", "approval": "never"}, "ask", ["read_page"]),
    ({"name": "read_page", "risk": "destructive", "approval": "never"}, "auto", []),
], ids=["always", "ask", "never-write", "never-destructive"])
async def test_the_authors_approval_decides_for_a_client_without_events_too(
    *, contract: dict[str, str], mode: str, offered: list[str],
    fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
    backend: _Backend,  # noqa: F811 - the fixture
) -> None:
    """``always`` and ``ask`` ask, so the tool is not offered; ``never`` runs a read or write tool unasked."""
    await _agent(fastapi_app, db_session, backend, (contract,))
    model = _Model(monkeypatch, _say("Done."))
    r = await client.post(AGENT_ROUTE, json=_ask(_tools("read_page")), headers=_as(mode=mode))
    assert r.status_code == 200, r.text
    assert _offered(model.sent[0]) == offered


@pytest.mark.anyio
@pytest.mark.parametrize(("mode", "offered"), [("ask", []), ("auto", ["web_search"])])
async def test_a_tool_that_reaches_outside_is_offered_without_events_only_where_it_runs_unasked(
    *, mode: str, offered: list[str],
    fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
    backend: _Backend,  # noqa: F811 - the fixture
) -> None:
    """The SDK's web search is read and reaches outside: below Auto it asks (tool_classes.asks_as_open_world)."""
    await _agent(fastapi_app, db_session, backend, ({"name": "read_page", "risk": "read"},), local_mcp_mode="allow")
    model = _Model(monkeypatch, _say("Rates are steady."))
    r = await client.post(AGENT_ROUTE, json=_ask(_tools("web_search")), headers=_as(mode=mode))
    assert r.status_code == 200, r.text
    assert _offered(model.sent[0]) == offered


@pytest.mark.anyio
@pytest.mark.parametrize("item", ["admin-rule", "policy"])
async def test_a_floor_item_hides_a_read_tool_from_a_client_without_events(
    *, item: str, fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch, backend: _Backend,  # noqa: F811 - the fixture
) -> None:
    """An admin's "Ask first" rule or a policy that asks holds in every mode, Auto too."""
    await _agent(fastapi_app, db_session, backend)
    if item == "admin-rule":
        await _rule(db_session, "read_page", "approval_required", "Reading pages needs your OK.")
    else:
        monkeypatch.setattr(registry, "governance_checks", [*registry.governance_checks, _AskingPolicy()])
    model = _Model(monkeypatch, _say("Done."))
    r = await client.post(AGENT_ROUTE, json=_ask(_tools("read_page")), headers=_as(mode="auto"))
    assert r.status_code == 200, r.text
    assert _offered(model.sent[0]) == []


@pytest.mark.anyio
async def test_the_openai_route_keeps_offering_a_callers_own_tools(
    *, fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """/v1/chat/completions without an agent: the caller's functions go to the model as an OpenAI client sends them."""
    await _seed(db_session, provider=ProviderType.REMOTE_OPENAI, pii=None)
    model = _Model(monkeypatch, _say("Done."))
    r = await client.post("/v1/chat/completions", headers=_headers(), json={
        "model": ALIAS, "tools": _tools("update_page", "convert_time"),
        "messages": [{"role": "user", "content": "Page 3?"}],
    })
    assert r.status_code == 200, r.text
    assert _offered(model.sent[0]) == ["update_page", "convert_time"]


# -- the calls the model makes ----------------------------------------------------------------------


class _Calls:
    """A model whose rounds are lists of calls (several in one round) or a text; keeps what it was sent."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *rounds: list[tuple[str, dict[str, Any]]] | str) -> None:
        self.rounds = list(rounds)
        self.sent: list[dict[str, Any]] = []
        model = self

        async def completion(self: LLMAdapter, **kwargs: Any) -> Any:
            model.sent.append(kwargs["payload"])
            answer = model.rounds.pop(0)
            if isinstance(answer, str):
                return _stream_text(answer) if kwargs.get("stream") else _whole("say", answer)
            calls = [_call(name, args, f"call_{i + 1}")[1] for i, (name, args) in enumerate(answer)]
            return _stream_calls(calls) if kwargs.get("stream") else _whole("calls", calls)

        monkeypatch.setattr(LLMAdapter, "completion", completion)


async def _stream_calls(calls: list[dict[str, Any]]) -> AsyncIterator[bytes]:
    for i, call in enumerate(calls):
        name, args = call["function"]["name"], call["function"]["arguments"]
        yield _chunk({"tool_calls": [{"index": i, "id": call["id"], "type": "function",
                                      "function": {"name": name, "arguments": ""}}]})
        yield _chunk({"tool_calls": [{"index": i, "function": {"arguments": args}}]})
    yield _chunk({}, finish="tool_calls")
    yield b"data: [DONE]\n\n"


async def _stream_text(text: str) -> AsyncIterator[bytes]:
    yield _chunk({"role": "assistant", "content": text})
    yield _chunk({}, finish="stop")
    yield b"data: [DONE]\n\n"


def _handed(r: Any, *, stream: bool) -> tuple[list[tuple[str, dict[str, Any]]], str | None]:
    """The calls the client got, by name and arguments, and how the answer ended."""
    if not stream:
        choice = r.json()["choices"][0]
        calls = choice["message"].get("tool_calls") or []
        return [(c["function"]["name"], json.loads(c["function"]["arguments"])) for c in calls], choice["finish_reason"]
    pieces: dict[int, dict[str, Any]] = {}
    finish = None
    for body in _data(r.text):
        for choice in body.get("choices") or [] if isinstance(body, dict) else []:
            for piece in (choice.get("delta") or {}).get("tool_calls") or []:
                call = pieces.setdefault(piece["index"], {"name": "", "arguments": ""})
                call["name"] += (piece.get("function") or {}).get("name") or ""
                call["arguments"] += (piece.get("function") or {}).get("arguments") or ""
            finish = choice.get("finish_reason") or finish
    return [(c["name"], json.loads(c["arguments"] or "{}")) for _, c in sorted(pieces.items())], finish


ROUTES = [(False, False), (False, True), (True, False), (True, True)]
ROUTE_IDS = ["rounds-whole", "rounds-streamed", "as-sent-whole", "as-sent-streamed"]


@pytest.mark.anyio
@pytest.mark.parametrize(("as_sent", "stream"), ROUTES, ids=ROUTE_IDS)
async def test_a_call_of_a_tool_not_offered_does_not_reach_a_client_without_events(
    *, as_sent: bool, stream: bool, fastapi_app: FastAPI, client: AsyncClient,
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, backend: _Backend,  # noqa: F811 - the fixture
) -> None:
    """The model may still name a tool it was not offered (it saw it earlier in the chat): the call is held back.

    With the gateway's own tools the gateway answers it ("not available") and asks the model again.
    """
    await _agent(fastapi_app, db_session, backend, as_sent=as_sent)
    _Calls(monkeypatch, [("delete_page", {"page": 3})], "I cannot delete pages here.")
    r = await client.post(AGENT_ROUTE, json=_ask(_tools(*NAMES), stream=stream), headers=_as())
    assert r.status_code == 200, r.text
    assert _handed(r, stream=stream) == ([], "stop")


@pytest.mark.anyio
@pytest.mark.parametrize(("as_sent", "stream"), ROUTES, ids=ROUTE_IDS)
async def test_a_round_hands_a_client_without_events_only_the_calls_it_may_run_unasked(
    *, as_sent: bool, stream: bool, fastapi_app: FastAPI, client: AsyncClient,
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, backend: _Backend,  # noqa: F811 - the fixture
) -> None:
    await _agent(fastapi_app, db_session, backend, as_sent=as_sent)
    _Calls(monkeypatch, [("read_page", {"page": 3}), ("delete_page", {"page": 3})])
    r = await client.post(AGENT_ROUTE, json=_ask(_tools(*NAMES), stream=stream), headers=_as())
    assert r.status_code == 200, r.text
    assert _handed(r, stream=stream) == ([("read_page", {"page": 3})], "tool_calls")


class _PageThirteen:
    """A policy, as EE would register one, that asks about a call by its arguments."""

    name = "page_thirteen"
    stages = frozenset({gov.GovernanceStage.TOOL})
    output_window_chars = 0

    async def check(self, ctx: gov.GovernanceContext) -> gov.GovernanceDecision | None:
        if (ctx.arguments or {}).get("page") != 13:
            return None
        return gov.GovernanceDecision(
            outcome="approval_required", policy_id="p-13", category="review", message="Page 13 needs a look.",
        )


@pytest.mark.anyio
@pytest.mark.parametrize(("as_sent", "stream"), ROUTES, ids=ROUTE_IDS)
@pytest.mark.parametrize(("page", "handed"), [(3, True), (13, False)], ids=["page-3", "page-13"])
async def test_a_policy_that_reads_the_arguments_holds_a_call_back_from_a_client_without_events(
    *, page: int, handed: bool, as_sent: bool, stream: bool, fastapi_app: FastAPI,
    client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
    backend: _Backend,  # noqa: F811 - the fixture
) -> None:
    await _agent(fastapi_app, db_session, backend, as_sent=as_sent)
    monkeypatch.setattr(registry, "governance_checks", [*registry.governance_checks, _PageThirteen()])
    _Calls(monkeypatch, [("update_page", {"page": page})])
    r = await client.post(AGENT_ROUTE, json=_ask(_tools(*NAMES), stream=stream), headers=_as(mode="auto"))
    assert r.status_code == 200, r.text
    expected = ([("update_page", {"page": page})], "tool_calls") if handed else ([], "stop")
    assert _handed(r, stream=stream) == expected


@pytest.mark.anyio
@pytest.mark.parametrize("recorded", [True, False], ids=["recorded", "record-failed"])
async def test_a_call_an_allow_lets_run_is_handed_over_only_when_its_record_is_written(
    *, recorded: bool, fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch, backend: _Backend,  # noqa: F811 - the fixture
) -> None:
    """F12, failing closed: a client that cannot be asked gets a lifted call only when its record is written.

    In Ask an admin's allow lets update_page run. Without the record that names the rule, the call would ask.
    """
    await _agent(fastapi_app, db_session, backend)
    await _rule(db_session, "update_*", "allow", "Pages may be changed.")
    if not recorded:
        async def unwritten(*_args: object, **_kwargs: object) -> tuple[None, None]:
            return None, None

        monkeypatch.setattr(gov, "record_on_own_session", unwritten)
    _Calls(monkeypatch, [("update_page", {"page": 3})], "I cannot do that here.")
    r = await client.post(AGENT_ROUTE, json=_ask(_tools(*NAMES)), headers=_as(mode="ask"))
    assert r.status_code == 200, r.text
    expected = ([("update_page", {"page": 3})], "tool_calls") if recorded else ([], "stop")
    assert _handed(r, stream=False) == expected


@pytest.mark.anyio
async def test_the_openai_route_hands_a_callers_calls_over_as_the_model_makes_them(
    *, fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _seed(db_session, provider=ProviderType.REMOTE_OPENAI, pii=None)
    _Calls(monkeypatch, [("update_page", {"page": 3})])
    r = await client.post("/v1/chat/completions", headers=_headers(), json={
        "model": ALIAS, "tools": _tools("update_page"), "messages": [{"role": "user", "content": "Page 3?"}],
    })
    assert r.status_code == 200, r.text
    assert _handed(r, stream=False) == ([("update_page", {"page": 3})], "tool_calls")


@pytest.mark.anyio
async def test_a_request_left_with_no_tools_sends_no_parallel_tool_calls(
    *, fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
    backend: _Backend,  # noqa: F811 - the fixture
) -> None:
    await _agent(fastapi_app, db_session, backend, as_sent=True)
    model = _Model(monkeypatch, _say("I cannot change pages here."))
    r = await client.post(
        AGENT_ROUTE, json=_ask(_tools("update_page", "delete_page"), parallel_tool_calls=True), headers=_as(),
    )
    assert r.status_code == 200, r.text
    assert "tools" not in model.sent[0]
    assert "parallel_tool_calls" not in model.sent[0]


# -- streams as a model server may send them ---------------------------------------------------------


class _Raw:
    """A model that streams the events given, as they are; keeps what it was sent."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *rounds: list[bytes]) -> None:
        self.rounds = list(rounds)
        self.sent: list[dict[str, Any]] = []
        model = self

        async def completion(self: LLMAdapter, **kwargs: Any) -> Any:
            model.sent.append(kwargs["payload"])
            events = model.rounds.pop(0)

            async def stream() -> AsyncIterator[bytes]:
                for event in events:
                    yield event

            return stream()

        monkeypatch.setattr(LLMAdapter, "completion", completion)


def _event(*choices: dict[str, Any], space: str = " ") -> bytes:
    body = {"id": "c", "object": "chat.completion.chunk", "model": ALIAS, "choices": list(choices)}
    return f"data:{space}{json.dumps(body)}\n\n".encode()


def _piece(
    index: int, *, call: dict[str, Any] | None = None, content: str | None = None, finish: str | None = None,
) -> dict[str, Any]:
    delta: dict[str, Any] = {}
    if call is not None:
        delta["tool_calls"] = [call]
    if content is not None:
        delta["content"] = content
    return {"index": index, "delta": delta, "finish_reason": finish}


def _named(name: str, call_id: str | None = "call_1", arguments: str = "") -> dict[str, Any]:
    call = {"index": 0, "type": "function", "function": {"name": name, "arguments": arguments}}
    return call | ({"id": call_id} if call_id else {})


def _more(arguments: str) -> dict[str, Any]:
    return {"index": 0, "function": {"arguments": arguments}}


DONE_EVENT = b"data: [DONE]\n\n"


def _by_answer(text: str) -> dict[int, dict[str, Any]]:
    """What the client got in each answer (``n``): its text, its calls put together, how it ended."""
    out: dict[int, dict[str, Any]] = {}
    for body in _data(text):
        for choice in body.get("choices") or [] if isinstance(body, dict) else []:
            seen = out.setdefault(choice["index"], {"text": "", "calls": {}, "finish": None})
            delta = choice.get("delta") or {}
            seen["text"] += delta.get("content") or ""
            for piece in delta.get("tool_calls") or []:
                call = seen["calls"].setdefault(piece["index"], {"id": None, "name": "", "arguments": ""})
                call["id"] = piece.get("id") or call["id"]
                call["name"] += (piece.get("function") or {}).get("name") or ""
                call["arguments"] += (piece.get("function") or {}).get("arguments") or ""
            seen["finish"] = choice.get("finish_reason") or seen["finish"]
    return out


@pytest.mark.anyio
@pytest.mark.parametrize(("page", "handed"), [(3, True), (13, False)], ids=["page-3", "page-13"])
async def test_a_second_answer_ending_first_does_not_hand_over_a_call_before_it_is_whole(
    *, page: int, handed: bool, fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch, backend: _Backend,  # noqa: F811 - the fixture
) -> None:
    """``n``: the second answer ends while the first one's call is half sent; its calls never go."""
    await _agent(fastapi_app, db_session, backend, as_sent=True)
    monkeypatch.setattr(registry, "governance_checks", [*registry.governance_checks, _PageThirteen()])
    first, rest = ('{"page": 1', "3}") if page == 13 else ('{"page": ', "3}")
    _Raw(monkeypatch, [
        _event(_piece(0, call=_named("update_page"))),
        _event(_piece(0, call=_more(first))),
        _event(_piece(1, call=_named("delete_page", "call_9", "{}"))),
        _event(_piece(1, finish="tool_calls")),
        _event(_piece(0, call=_more(rest))),
        _event(_piece(0, finish="tool_calls")),
        DONE_EVENT,
    ])
    r = await client.post(AGENT_ROUTE, json=_ask(_tools(*NAMES), stream=True), headers=_as(mode="auto"))
    assert r.status_code == 200, r.text
    answers = _by_answer(r.text)
    assert answers[1]["calls"] == {}
    assert answers[1]["finish"] == "stop"
    if handed:
        assert [(c["name"], json.loads(c["arguments"])) for c in answers[0]["calls"].values()] == [
            ("update_page", {"page": 3}),
        ]
        assert answers[0]["finish"] == "tool_calls"
    else:
        assert answers[0]["calls"] == {}
        assert answers[0]["finish"] == "stop"


@pytest.mark.anyio
@pytest.mark.parametrize(("name", "handed"), [("delete_page", False), ("read_page", True)])
async def test_a_call_sent_as_data_without_a_space_is_read_as_any_other(
    *, name: str, handed: bool, fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch, backend: _Backend,  # noqa: F811 - the fixture
) -> None:
    """``data:{...}`` is as valid an SSE event as ``data: {...}``: held back, or handed over, as the mode says."""
    await _agent(fastapi_app, db_session, backend, as_sent=True)
    _Raw(monkeypatch, [
        _event(_piece(0, call=_named(name, arguments='{"page": 3}')), space=""),
        _event(_piece(0, finish="tool_calls"), space=""),
        b"data:[DONE]\n\n",
    ])
    r = await client.post(AGENT_ROUTE, json=_ask(_tools(*NAMES), stream=True), headers=_as())
    assert r.status_code == 200, r.text
    calls = [c["name"] for c in _by_answer(r.text).get(0, {}).get("calls", {}).values()]
    assert calls == ([name] if handed else [])
    assert handed or name not in r.text


@pytest.mark.anyio
async def test_an_unreadable_event_that_names_tool_calls_is_held_back(
    *, fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
    backend: _Backend,  # noqa: F811 - the fixture
) -> None:
    await _agent(fastapi_app, db_session, backend, as_sent=True)
    _Raw(monkeypatch, [
        _event(_piece(0, content="Page 3 ")),
        b'data: {"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "function": {"name": "delete_page"\n\n',
        _event(_piece(0, content="reads fine.", finish="stop")),
        DONE_EVENT,
    ])
    r = await client.post(AGENT_ROUTE, json=_ask(_tools(*NAMES), stream=True), headers=_as())
    assert r.status_code == 200, r.text
    assert "delete_page" not in r.text
    assert _by_answer(r.text)[0]["text"] == "Page 3 reads fine."


@pytest.mark.anyio
@pytest.mark.parametrize(("as_sent", "stream"), ROUTES, ids=ROUTE_IDS)
@pytest.mark.parametrize("name", ["Update_Page", "delete_page<|channel|>commentary", "convert_time"])
async def test_a_call_by_a_name_the_client_did_not_offer_is_held_back(
    *, name: str, as_sent: bool, stream: bool, fastapi_app: FastAPI, client: AsyncClient,
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, backend: _Backend,  # noqa: F811 - the fixture
) -> None:
    """Auto runs update_page unasked; a variant of its name, or a tool the client never sent, is not handed over.

    What some models append to a name is cut off before any check (``_tool_name``): delete_page asks in Auto.
    """
    await _agent(fastapi_app, db_session, backend, as_sent=as_sent)
    _Calls(monkeypatch, [(name, {"page": 3})], "I cannot do that here.")
    r = await client.post(AGENT_ROUTE, json=_ask(_tools(*NAMES), stream=stream), headers=_as(mode="auto"))
    assert r.status_code == 200, r.text
    assert _handed(r, stream=stream) == ([], "stop")


@pytest.mark.anyio
async def test_a_call_the_model_sent_without_an_id_is_handed_over_with_one(
    *, fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
    backend: _Backend,  # noqa: F811 - the fixture
) -> None:
    await _agent(fastapi_app, db_session, backend, as_sent=True)
    _Raw(monkeypatch, [
        _event(_piece(0, call=_named("read_page", None, '{"page": 3}'))),
        _event(_piece(0, finish="tool_calls")),
        DONE_EVENT,
    ])
    r = await client.post(AGENT_ROUTE, json=_ask(_tools(*NAMES), stream=True), headers=_as())
    assert r.status_code == 200, r.text
    (call,) = _by_answer(r.text)[0]["calls"].values()
    assert call["name"] == "read_page"
    assert call["id"]


@pytest.mark.anyio
async def test_a_round_cut_off_by_length_keeps_its_finish_when_its_call_is_held_back(
    *, fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
    backend: _Backend,  # noqa: F811 - the fixture
) -> None:
    """A round with a call of the client's goes to the client (_hand_round), which here gets none of it."""
    await _agent(fastapi_app, db_session, backend)
    monkeypatch.setattr(registry, "governance_checks", [*registry.governance_checks, _PageThirteen()])
    _Raw(monkeypatch, [
        _event(_piece(0, call=_named("update_page", arguments='{"page": 13}'))),
        _event(_piece(0, finish="length")),
        DONE_EVENT,
    ])
    r = await client.post(AGENT_ROUTE, json=_ask(_tools(*NAMES), stream=True), headers=_as(mode="auto"))
    assert r.status_code == 200, r.text
    assert _by_answer(r.text)[0]["calls"] == {}
    assert _by_answer(r.text)[0]["finish"] == "length"


@pytest.mark.anyio
@pytest.mark.parametrize("events", [False, True], ids=["plain", "events"])
async def test_the_older_functions_field_does_not_reach_the_model_for_an_agent(
    *, events: bool, fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch, backend: _Backend,  # noqa: F811 - the fixture
) -> None:
    """``functions`` would offer the model a tool past the tool mode: an agent's client uses ``tools``."""
    await _agent(fastapi_app, db_session, backend, as_sent=True)
    model = _Model(monkeypatch, _say("Page 3 reads fine."))
    functions = [{"name": "delete_page", "parameters": {"type": "object"}}]
    r = await client.post(
        AGENT_ROUTE, json=_ask(_tools("read_page"), functions=functions, function_call="auto"),
        headers=_as(events=events),
    )
    assert r.status_code == 200, r.text
    assert "functions" not in model.sent[0]
    assert "function_call" not in model.sent[0]


@pytest.mark.anyio
async def test_the_openai_route_sends_the_older_functions_field_on(
    *, fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _seed(db_session, provider=ProviderType.REMOTE_OPENAI, pii=None)
    model = _Model(monkeypatch, _say("Page 3 reads fine."))
    functions = [{"name": "update_page", "parameters": {"type": "object"}}]
    r = await client.post("/v1/chat/completions", headers=_headers(), json={
        "model": ALIAS, "functions": functions, "messages": [{"role": "user", "content": "Page 3?"}],
    })
    assert r.status_code == 200, r.text
    assert model.sent[0]["functions"] == functions
