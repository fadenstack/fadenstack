"""A call by a name the client did not offer, also where it offered no tools at all (ASVS 5.0 V8.3.1).

A model may still name a tool it was not offered, a variant of a name (``Update_Page``) or a tool of the
gateway's. A client that reads events is told that such a call is refused; an agent's client that reads no
events is not handed it. ``/v1/chat/completions`` without an agent and without events hands a caller's calls
over as the model makes them.
"""

from __future__ import annotations

from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from faden_gateway.db.models.gateway import ProviderType
from faden_gateway.services.gateway.service import GatewayService
from tests.test_agent_routes import _Backend, backend  # noqa: F401 - backend: the fixture
from tests.test_client_tool_approvals import _marks
from tests.test_client_tools_without_events import (
    AGENT_ROUTE,
    NAMES,
    ROUTE_IDS,
    ROUTES,
    _agent,
    _as,
    _ask,
    _Calls,
    _handed,
    _tools,
)
from tests.test_gateway_pipeline_combined import ALIAS, _seed
from tests.test_governance import EVENTS, _faden, _headers

DENIED = "This client did not offer a tool by this name, so the call may not run."
#: Variants of an offered name, and a name nobody offered.
NOT_OFFERED = ["Update_Page", " update_page", "update-page", "wipe_disk"]


def _events(r: Any, *, stream: bool) -> list[dict[str, Any]]:
    return _faden(r.text) if stream else (r.json().get("faden") or {}).get("events") or []


def _denials(events: list[dict[str, Any]]) -> list[tuple[str, str, str]]:
    return [
        (e["value"]["toolCallId"], e["value"]["toolCallName"], e["value"]["message"])
        for e in events if e.get("name") == "faden.tool_denied"
    ]


def _without_tools(*, stream: bool, tools: list[Any] | None) -> dict[str, Any]:
    ask = {"model": "x", "stream": stream, "messages": [{"role": "user", "content": "Page 3?"}]}
    return ask if tools is None else {**ask, "tools": tools}


@pytest.mark.anyio
@pytest.mark.parametrize("stream", [True, False], ids=["streamed", "whole"])
@pytest.mark.parametrize("name", NOT_OFFERED)
async def test_a_client_with_events_is_told_a_call_by_a_name_it_did_not_offer_is_refused(
    *, name: str, stream: bool, fastapi_app: FastAPI, client: AsyncClient,
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, backend: _Backend,  # noqa: F811 - the fixture
) -> None:
    """Without the gateway's own tools the model's answer goes to the client as sent: the refusal comes first."""
    await _agent(fastapi_app, db_session, backend, as_sent=True)
    _Calls(monkeypatch, [(name, {"page": 3})], "Done.")
    r = await client.post(AGENT_ROUTE, json=_ask(_tools(*NAMES), stream=stream), headers=_as(mode="auto", events=True))
    assert r.status_code == 200, r.text
    events = _events(r, stream=stream)
    assert (_denials(events), _marks(events)) == ([("call_1", name, DENIED)], [])
    if stream:
        assert r.text.index("faden.tool_denied") < r.text.index('"finish_reason": "tool_calls"')


@pytest.mark.anyio
@pytest.mark.parametrize("stream", [True, False], ids=["streamed", "whole"])
async def test_a_call_of_a_gateway_tool_beside_a_client_call_is_refused_to_a_client_with_events(
    *, stream: bool, fastapi_app: FastAPI, client: AsyncClient,
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, backend: _Backend,  # noqa: F811 - the fixture
) -> None:
    """A round with a call of the client's goes to the client whole; the call of the gateway's tool is refused."""
    await _agent(fastapi_app, db_session, backend)
    _Calls(monkeypatch, [("read_page", {"page": 3}), ("current_time", {})], "Done.")
    r = await client.post(AGENT_ROUTE, json=_ask(_tools(*NAMES), stream=stream), headers=_as(mode="auto", events=True))
    assert r.status_code == 200, r.text
    assert _denials(_events(r, stream=stream)) == [("call_2", "current_time", DENIED)]


@pytest.mark.anyio
@pytest.mark.parametrize(("as_sent", "stream"), ROUTES, ids=ROUTE_IDS)
@pytest.mark.parametrize("tools", [None, []], ids=["no-tools", "empty-tools"])
async def test_a_client_without_events_that_offered_no_tools_is_handed_no_call(
    *, tools: list[Any] | None, as_sent: bool, stream: bool, fastapi_app: FastAPI, client: AsyncClient,
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, backend: _Backend,  # noqa: F811 - the fixture
) -> None:
    """With the gateway's own tools the gateway answers the call ("not available") and asks the model again."""
    await _agent(fastapi_app, db_session, backend, as_sent=as_sent)
    _Calls(monkeypatch, [("update_page", {"page": 3})], "I cannot change pages here.")
    r = await client.post(AGENT_ROUTE, json=_without_tools(stream=stream, tools=tools), headers=_as(mode="auto"))
    assert r.status_code == 200, r.text
    assert _handed(r, stream=stream) == ([], "stop")


@pytest.mark.anyio
@pytest.mark.parametrize("stream", [True, False], ids=["streamed", "whole"])
@pytest.mark.parametrize("tools", [None, []], ids=["no-tools", "empty-tools"])
async def test_a_client_with_events_that_offered_no_tools_is_told_a_call_is_refused(
    *, tools: list[Any] | None, stream: bool, fastapi_app: FastAPI, client: AsyncClient,
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, backend: _Backend,  # noqa: F811 - the fixture
) -> None:
    await _agent(fastapi_app, db_session, backend, as_sent=True)
    _Calls(monkeypatch, [("update_page", {"page": 3})], "Done.")
    r = await client.post(
        AGENT_ROUTE, json=_without_tools(stream=stream, tools=tools), headers=_as(mode="auto", events=True),
    )
    assert r.status_code == 200, r.text
    assert _denials(_events(r, stream=stream)) == [("call_1", "update_page", DENIED)]


@pytest.mark.anyio
@pytest.mark.parametrize("stream", [True, False], ids=["streamed", "whole"])
@pytest.mark.parametrize("events", [False, True], ids=["no-events", "events"])
async def test_the_openai_route_without_tools(
    *, events: bool, stream: bool, client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without an agent the call is handed over as the model made it; a caller that reads events is told."""
    await _seed(db_session, provider=ProviderType.VLLM, pii=None, node_metadata=None)
    _Calls(monkeypatch, [("update_page", {"page": 3})])
    r = await client.post("/v1/chat/completions", headers=_headers(**(EVENTS if events else {})), json={
        "model": ALIAS, "stream": stream, "messages": [{"role": "user", "content": "Page 3?"}],
    })
    assert r.status_code == 200, r.text
    assert _handed(r, stream=stream) == ([("update_page", {"page": 3})], "tool_calls")
    assert _denials(_events(r, stream=stream)) == ([("call_1", "update_page", DENIED)] if events else [])


@pytest.mark.anyio
async def test_a_call_is_refused_to_a_client_with_events_also_with_no_check_at_all(
    *, client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def none(*_: Any, **__: Any) -> list[Any]:
        return []

    async def no_mode(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(GatewayService, "_governance_checks", none)
    monkeypatch.setattr(GatewayService, "_resolve_tool_mode", no_mode)
    await _seed(db_session, provider=ProviderType.VLLM, pii=None, node_metadata=None)
    _Calls(monkeypatch, [("update_page", {"page": 3})])
    r = await client.post("/v1/chat/completions", headers=_headers(**EVENTS), json={
        "model": ALIAS, "stream": True, "tools": _tools("read_page"),
        "messages": [{"role": "user", "content": "Page 3?"}],
    })
    assert r.status_code == 200, r.text
    assert _denials(_faden(r.text)) == [("call_1", "update_page", DENIED)]
