"""The gateway gives a call without an id (or with a repeated one) its own id: one verdict per call.

Verdicts, approvals and results are keyed by the call's id. Two calls a model sent without ids shared the
key "": one verdict for both, and approving one ran the other. Events about such a call carry
``toolCallIndex``, its place in the round. A stream passed on as the model sent it keeps the model's ids, so
there the place is all that tells two calls with one id apart.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient, Response
from sqlalchemy.ext.asyncio import AsyncSession

from faden_gateway.db.models.gateway import ProviderType
from faden_gateway.services.gateway import governance as gov
from faden_gateway.services.gateway import grants
from faden_gateway.services.gateway.llm_adapter import LLMAdapter
from faden_gateway.services.gateway.service import _call_index, _Prepared
from faden_gateway.services.gateway.tool_stream import GATEWAY_ID_PREFIX, assign_ids
from tests.test_agent_routes import _agent_token, _Backend, _profile, backend  # noqa: F401
from tests.test_gateway_knowledge_tools import _chunk, _Knowledge, _stream, _whole
from tests.test_gateway_pipeline_combined import ALIAS, _seed
from tests.test_governance import EVENTS, _clean, _decisions, _faden, _headers, _rule, _setup  # noqa: F401
from tests.test_tool_modes import _classify

GRANT = uuid.uuid4()


def test_missing_and_repeated_ids_get_the_gateways_own_and_others_stay() -> None:
    calls: list[dict[str, Any]] = [{"id": ""}, {}, {"id": "call_7"}, {"id": "call_7"}, {"id": "call_8"}]
    assigned = assign_ids(calls)
    ids = [c["id"] for c in calls]
    assert len(set(ids)) == 5, "every call its own id"
    assert ids[2] == "call_7" and ids[4] == "call_8", "the model's own ids are kept"
    assert assigned == {ids[0], ids[1], ids[3]}
    assert all(i.startswith(GATEWAY_ID_PREFIX) for i in assigned)
    assert assign_ids(calls) == set(), "a round with its own ids is left as it is"


def _grants(monkeypatch: pytest.MonkeyPatch) -> list[grants.Call]:
    """Every call a grant is looked up for is covered by one."""
    asked: list[grants.Call] = []

    async def cover_call(bind: Any, owner: grants.Owner, call: grants.Call, kinds: Any = ()) -> grants.Covered:
        asked.append(call)
        return grants.Covered(GRANT, uuid.uuid4(), "calls")

    monkeypatch.setattr(grants, "cover_call", cover_call)
    return asked


async def _two_calls_without_ids() -> AsyncIterator[bytes]:
    """A model that sends two calls in one round and gives neither an id."""
    first = {"index": 0, "id": "", "type": "function",
             "function": {"name": "knowledge_search", "arguments": json.dumps({"query": "alpha"})}}
    second = {"index": 1, "id": "", "type": "function",
              "function": {"name": "knowledge_search", "arguments": json.dumps({"query": "beta"})}}
    yield _chunk({"role": "assistant", "tool_calls": [first]})
    yield _chunk({"tool_calls": [second]})
    yield _chunk({}, finish="tool_calls")
    yield b"data: [DONE]\n\n"


@pytest.mark.anyio
async def test_two_calls_without_ids_get_separate_verdicts_and_approving_one_never_runs_the_other(
    fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _setup(fastapi_app, db_session)
    await _rule(db_session, "knowledge_search", "approval_required", "Searching needs your OK.")
    knowledge = _Knowledge(monkeypatch)
    sent: list[dict[str, Any]] = []
    rounds = [_two_calls_without_ids, lambda: _stream("say", "Done.")]

    async def completion(self: LLMAdapter, **kwargs: Any) -> Any:
        sent.append(kwargs["payload"])
        return rounds.pop(0)()

    monkeypatch.setattr(LLMAdapter, "completion", completion)

    async def answer_first_yes_then_no() -> None:
        answered: list[str] = []
        for _ in range(400):
            waiting = [a for a in gov.approvals.waiting() if a not in answered]
            if waiting:
                approved = not answered
                r = await client.post(f"/v1/approvals/{waiting[0]}", headers=_headers(), json={"approved": approved})
                assert r.status_code == 200, r.text
                answered.append(waiting[0])
                if len(answered) == 2:
                    return
            await asyncio.sleep(0.01)
        raise AssertionError(f"asked {len(answered)} times, not twice")

    ask = client.post("/v1/chat/completions", headers=_headers(**EVENTS), json={
        "model": ALIAS, "stream": True, "messages": [{"role": "user", "content": "Search both."}],
    })
    r, _ = await asyncio.gather(ask, answer_first_yes_then_no())
    assert r.status_code == 200, r.text

    asked = [e["value"] for e in _faden(r.text) if e.get("name") == "faden.approval_required"]
    assert len(asked) == 2
    assert asked[0]["toolCallId"] != asked[1]["toolCallId"]
    assert all(a["toolCallId"].startswith(GATEWAY_ID_PREFIX) for a in asked)
    assert [a["toolCallIndex"] for a in asked] == [0, 1]

    assert [s["query"] for s in knowledge.searches] == ["alpha"], "only the approved call ran"
    turn, *results = sent[1]["messages"][-3:]
    assert [c["id"] for c in turn["tool_calls"]] == [a["toolCallId"] for a in asked], "the model sees the same ids"
    by_id = {m["tool_call_id"]: m["content"] for m in results}
    assert "The user declined." in by_id[asked[1]["toolCallId"]]
    assert "The user declined." not in by_id[asked[0]["toolCallId"]]


def _one_round(
    monkeypatch: pytest.MonkeyPatch, shared: str | None, *asked: tuple[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    """The model calls every tool of *asked* in one round, under one id, and then answers. Gives what it was sent."""
    calls = [
        {"id": shared, "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}
        for name, arguments in asked
    ]
    sent: list[dict[str, Any]] = []

    async def stream() -> AsyncIterator[bytes]:
        yield _chunk({"role": "assistant", "tool_calls": [{"index": i, **c} for i, c in enumerate(calls)]})
        yield _chunk({}, finish="tool_calls")
        yield b"data: [DONE]\n\n"

    async def completion(self: LLMAdapter, **kwargs: Any) -> Any:
        sent.append(kwargs["payload"])
        first = len(sent) == 1
        if kwargs.get("stream"):
            return stream() if first else _stream("say", "Done.")
        return _whole("calls", calls) if first else _whole("say", "Done.")

    monkeypatch.setattr(LLMAdapter, "completion", completion)
    return sent


async def _chat(client: AsyncClient, answer: Callable[[str], Awaitable[None]], *, stream: bool) -> Response:
    """One message, with *answer* called for each approval that waits."""

    async def person() -> None:
        while True:
            for approval_id in gov.approvals.waiting():
                await answer(approval_id)
            await asyncio.sleep(0.01)

    answering = asyncio.create_task(person())
    try:
        r = await asyncio.wait_for(client.post("/v1/chat/completions", headers=_headers(**EVENTS), json={
            "model": ALIAS, "stream": stream, "messages": [{"role": "user", "content": "When?"}],
        }), 10)
    finally:
        answering.cancel()
    assert r.status_code == 200, r.text
    return r


@pytest.mark.anyio
@pytest.mark.parametrize("stream", [True, False], ids=["streamed", "whole"])
@pytest.mark.parametrize("shared", ["call_x", "", None], ids=["one-id-twice", "empty-ids", "no-ids"])
async def test_a_refused_call_stays_refused_beside_one_the_person_approves(
    *, shared: str | None, stream: bool, fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The refused call comes first: under one id, the verdict on the second call would stand for both."""
    await _setup(fastapi_app, db_session)
    await _rule(db_session, "knowledge_search", "deny", "Searching is closed.")
    await _rule(db_session, "current_time", "approval_required", "The clock needs your OK.")
    knowledge = _Knowledge(monkeypatch)
    sent = _one_round(monkeypatch, shared, ("knowledge_search", {"query": "alpha"}), ("current_time", {}))

    async def approve(approval_id: str) -> None:
        await client.post(f"/v1/approvals/{approval_id}", headers=_headers(), json={"approved": True, "scope": "once"})

    await _chat(client, approve, stream=stream)
    assert knowledge.searches == [], "refused by the rule, whatever the person said about the other call"
    refused, clock = [m["content"] for m in sent[1]["messages"] if m.get("role") == "tool"]
    assert "Searching is closed." in refused
    assert "Searching is closed." not in clock


@pytest.mark.anyio
@pytest.mark.parametrize("shared", ["call_x", "", None], ids=["one-id-twice", "empty-ids", "no-ids"])
async def test_an_answer_for_the_chat_never_covers_a_destructive_call_beside_a_write(
    shared: str | None, fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each call is asked about as what it is, so an app that allows writes for a chat cannot answer for both."""
    await _setup(fastapi_app, db_session)
    await _classify(db_session, "knowledge_search", "destructive")
    await _classify(db_session, "current_time", "write")
    knowledge = _Knowledge(monkeypatch)
    sent = _one_round(monkeypatch, shared, ("knowledge_search", {"query": "alpha"}), ("current_time", {}))
    answers: list[int] = []

    async def for_this_chat_or_no(approval_id: str) -> None:
        url = f"/v1/approvals/{approval_id}"
        r = await client.post(url, headers=_headers(), json={"approved": True, "scope": "chat"})
        answers.append(r.status_code)
        if r.status_code == 409:
            await client.post(url, headers=_headers(), json={"approved": False})

    r = await _chat(client, for_this_chat_or_no, stream=True)
    assert answers == [409, 200]
    assert knowledge.searches == []
    declined, clock = [m["content"] for m in sent[1]["messages"] if m.get("role") == "tool"]
    assert "The user declined." in declined
    assert "The user declined." not in clock
    asked = [e["value"] for e in _faden(r.text) if e.get("name") == "faden.approval_required"]
    assert [(a["toolCallName"], a["toolClass"]) for a in asked] == [
        ("knowledge_search", "destructive"), ("current_time", "write"),
    ]


def test_events_carry_the_index_only_when_given() -> None:
    call = {"id": "call_1"}
    assert "toolCallIndex" not in gov.tool_denied_event(call, "t", "m", None)["value"]
    assert gov.tool_denied_event(call, "t", "m", None, index=1)["value"]["toolCallIndex"] == 1
    assert gov.client_approval_event(call, "t", "m", None, tool_class="read", rule=False, index=0)["value"][
        "toolCallIndex"] == 0
    assert gov.approval_event("a", call, "t", "m", 30, index=2)["value"]["toolCallIndex"] == 2


@pytest.mark.parametrize(("ids", "places"), [
    (["a", "b"], [None, None]),
    (["a", "a"], [0, 1]),
    (["a", "b", "a"], [0, None, 2]),
    (["", "b", None], [0, None, 2]),
    (["gateways", "b"], [0, None]),
])
def test_a_call_is_told_by_its_place_when_its_id_does_not_tell_it(
    ids: list[str | None], places: list[int | None],
) -> None:
    calls = [{"id": i, "function": {"name": "t"}} for i in ids]
    req = _Prepared(payload={}, assigned_call_ids={"gateways"})
    assert [_call_index(req, calls, c) for c in calls] == places


def _hands_over(monkeypatch: pytest.MonkeyPatch, *calls: tuple[str, str]) -> None:
    """A model that calls the client's own tools: each call's id and tool, as the model writes them."""
    async def stream() -> AsyncIterator[bytes]:
        for index, (call_id, name) in enumerate(calls):
            yield _chunk({"tool_calls": [{
                "index": index, "id": call_id, "type": "function", "function": {"name": name, "arguments": "{}"},
            }]})
        yield _chunk({}, finish="tool_calls")
        yield b"data: [DONE]\n\n"

    async def completion(self: LLMAdapter, **kwargs: Any) -> Any:
        return stream()

    monkeypatch.setattr(LLMAdapter, "completion", completion)


def _tools(*names: str) -> list[dict[str, Any]]:
    return [{"type": "function", "function": {"name": n, "parameters": {"type": "object"}}} for n in names]


@pytest.mark.anyio
@pytest.mark.parametrize("shared", ["call_x", ""], ids=["one-id-twice", "no-ids"])
async def test_two_client_calls_with_one_id_in_a_stream_passed_on_are_told_by_their_place(
    shared: str, fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _seed(db_session, provider=ProviderType.VLLM, pii=None, node_metadata=None)  # no gateway tools
    await _rule(db_session, "read_page", "approval_required", "Reading needs your OK.")
    await _rule(db_session, "delete_page", "deny", "Deleting is off.")
    _hands_over(monkeypatch, (shared, "read_page"), (shared, "delete_page"))
    r = await client.post("/v1/chat/completions", headers=_headers(**EVENTS), json={
        "model": ALIAS, "stream": True, "tools": _tools("read_page", "delete_page"),
        "messages": [{"role": "user", "content": "Tidy up."}],
    })
    assert r.status_code == 200, r.text
    # The first event says at the start that the refused tool was not offered.
    _, *events = [e for e in _faden(r.text) if e.get("name") in {"faden.approval_required", "faden.tool_denied"}]
    told = [(e["name"], e["value"]["toolCallName"], e["value"]["toolCallId"], e["value"].get("toolCallIndex"))
            for e in events]
    assert told == [
        ("faden.approval_required", "read_page", shared, 0), ("faden.tool_denied", "delete_page", shared, 1),
    ]
    assert r.text.count(f'"id": "{shared}"') == 2, "the calls go on as the model sent them"
    assert [d.tool_id for d in await _decisions(db_session)][-2:] == ["read_page", "delete_page"]


@pytest.mark.anyio
async def test_a_grant_covers_no_call_whose_id_another_call_has(
    fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
    backend: _Backend,  # noqa: F811 - the fixture
) -> None:
    """``faden.grant_used`` names a call by its id: the client would run both calls on the one grant."""
    await _seed(db_session, provider=ProviderType.VLLM, pii=None, node_metadata=None)  # no gateway tools
    backend.put(_profile(host_tool_contract=tuple(
        {"name": n, "risk": "write"} for n in ("update_page", "move_page", "add_page"))))
    fastapi_app.state.agent_directory.invalidate()
    looked_up = _grants(monkeypatch)
    _hands_over(monkeypatch, ("call_x", "update_page"), ("call_x", "move_page"), ("call_y", "add_page"))
    r = await client.post("/v1/agents/eplan-assistant/chat/completions", json={
        "model": "x", "stream": True, "tools": _tools("update_page", "move_page", "add_page"),
        "messages": [{"role": "user", "content": "Fix it."}],
    }, headers={"Authorization": f"Bearer {_agent_token()}", "X-Faden-Tool-Mode": "ask", **EVENTS})
    assert r.status_code == 200, r.text
    events = _faden(r.text)
    asked = [e["value"] for e in events if e.get("name") == "faden.approval_required"]
    assert [(a["toolCallName"], a["toolCallIndex"]) for a in asked] == [("update_page", 0), ("move_page", 1)]
    [used] = [e["value"] for e in events if e.get("name") == "faden.grant_used"]
    assert (used["toolCallId"], used["grantId"]) == ("call_y", str(GRANT))
    assert [c.call_id for c in looked_up] == ["call_y"], "no grant is counted for a call that asks"
