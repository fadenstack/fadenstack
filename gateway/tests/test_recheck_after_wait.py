"""The round's calls checked again after the person answered: a call a grant covers is held to today's policy too.

ASVS 5.0 V8.3.2: what an administrator changes applies at once. A round may wait minutes for its answers, one
question after the other, and a call a grant covered before the wait runs after it.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from faden_gateway.db.models.gateway import ApprovalGrant, ToolClassification, ToolRule
from faden_gateway.services import extensions
from faden_gateway.services.gateway import governance as gov
from faden_gateway.services.gateway import tool_classes as tc
from tests.test_agent_routes import _Backend, _profile, backend  # noqa: F401 - backend: the fixture
from tests.test_bypass import SUPPORTS, _bypass, _settings  # noqa: F401 - _settings: Bypass is allowed here
from tests.test_gateway_knowledge_tools import _call, _chunk, _Model, _say, _stream
from tests.test_governance import EVENTS, _clean, _faden, _rule  # noqa: F401 - _clean: the fixture
from tests.test_grant_limits import _seed_tool_model
from tests.test_grants import GRANTS, _auth, db_session, needs_postgres  # noqa: F401 - db_session: the fixture

CHANGED = "The tool policy changed before this call ran: "
#: What a test does while a question is open, given how many were answered before it.
Meanwhile = Callable[[int], Awaitable[None]]


@pytest.fixture
def ceiling(monkeypatch: pytest.MonkeyPatch) -> list[str | None]:
    """The limit every chat has, in a list of one: what a test puts there applies from the next read."""
    now: list[str | None] = [None]

    async def limit(_: tc.CeilingContext) -> str | None:
        return now[0]

    monkeypatch.setattr(extensions.registry, "tool_mode_ceilings", [limit])
    return now


@pytest.fixture
async def db(fastapi_app: FastAPI, db_session: AsyncSession) -> AsyncSession:  # noqa: F811 - the fixture
    """Postgres with a model that calls tools; ``current_time`` is a writing tool, so Ask asks about it."""
    await db_session.execute(delete(ToolRule))
    await db_session.execute(delete(ToolClassification))
    await _seed_tool_model(fastapi_app, db_session)
    db_session.add(ToolClassification(
        tenant_id="tenant-a", tool_pattern="current_time", tool_class="write", priority=10, open_world=False,
    ))
    await db_session.commit()
    return db_session


async def _reclassify(db: AsyncSession, tool_class: str) -> None:
    """``current_time`` in another class, as a worker sees it once its 30 s copy of the classes has run out."""
    await db.execute(update(ToolClassification).values(tool_class=tool_class))
    await db.commit()
    tc.class_rules.invalidate()


async def _round(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch, calls: dict[str, str], meanwhile: Meanwhile, *,
    mode: str = "ask",
) -> tuple[dict[str, str], list[str], int]:
    """One round with *calls* (id -> tool), every question approved after *meanwhile*.

    What the model was told per call, the ids the client heard were refused, and how many questions came.
    """
    async def stream(kind: str, value: Any) -> AsyncIterator[bytes]:
        if kind != "calls":
            async for piece in _stream(kind, value):
                yield piece
            return
        yield _chunk({"role": "assistant", "tool_calls": [
            {"index": i, "id": c["id"], "type": "function", "function": c["function"]} for i, c in enumerate(value)
        ]})
        yield _chunk({}, finish="tool_calls")
        yield b"data: [DONE]\n\n"

    monkeypatch.setattr("tests.test_gateway_knowledge_tools._stream", stream)
    model = _Model(monkeypatch, ("calls", [_call(tool, {}, i)[1] for i, tool in calls.items()]), _say("Done."))
    answered: list[str] = []

    async def approve() -> None:
        while True:
            for approval_id in [a for a in gov.approvals.waiting() if a not in answered]:
                await meanwhile(len(answered))
                answered.append(approval_id)
                r = await client.post(
                    f"/v1/agents/eplan-assistant/approvals/{approval_id}", headers=_auth(),
                    json={"approved": True, "scope": "once"},
                )
                assert r.status_code == 200, r.text
            await asyncio.sleep(0.01)

    person = asyncio.create_task(approve())
    try:
        r = await asyncio.wait_for(client.post("/v1/agents/eplan-assistant/chat/completions", json={
            "model": "x", "stream": True, "messages": [{"role": "user", "content": "What time is it?"}],
        }, headers={**_auth(), **SUPPORTS, "X-Faden-Tool-Mode": mode, **EVENTS}), 15)
    finally:
        person.cancel()
    assert r.status_code == 200, r.text
    told = {m["tool_call_id"]: str(m["content"]) for m in model.sent[-1]["messages"] if m.get("role") == "tool"}
    refused = [e["value"]["toolCallId"] for e in _faden(r.text) if e.get("name") == "faden.tool_denied"]
    return told, refused, len(answered)


async def _grant_one_call(client: AsyncClient) -> None:
    """A grant for a time that covers one call of ``current_time``: the next one in the round asks."""
    r = await client.post(GRANTS, headers=_auth(), json={
        "kind": "time", "tools": ["current_time"], "minutes": 30, "max_calls": 1,
    })
    assert r.status_code == 201, r.text


async def _calls_used(db: AsyncSession) -> int:
    return (await db.execute(select(ApprovalGrant.calls_used))).scalar_one()


@pytest.mark.anyio
@needs_postgres
@pytest.mark.parametrize(("change", "said", "refused"), [
    ("nothing", None, []),
    ("deny", "The clock is closed now.", ["covered", "asked"]),
    ("ask-first", "The clock needs a second look.", ["covered", "asked"]),
    # The person approved the other call for itself, and the chat's level still asks: that one runs.
    ("destructive", None, ["covered"]),
    ("read-only", "Only read-only tools are allowed in this chat.", ["covered", "asked"]),
    ("revoked", None, ["covered"]),
])
async def test_a_covered_call_is_held_to_what_changed_during_the_wait(
    *, change: str, said: str | None, refused: list[str], client: AsyncClient, db: AsyncSession,
    monkeypatch: pytest.MonkeyPatch, backend: _Backend, ceiling: list[str | None],  # noqa: F811 - the fixture
) -> None:
    await _grant_one_call(client)

    async def meanwhile(_: int) -> None:
        if change == "deny":
            await _rule(db, "current_time", "deny", "The clock is closed now.")
        elif change == "ask-first":
            await _rule(db, "current_time", "approval_required", "The clock needs a second look.")
        elif change == "destructive":
            await _reclassify(db, "destructive")
        elif change == "read-only":
            ceiling[0] = "read_only"
        elif change == "revoked":
            await db.execute(update(ApprovalGrant).values(status="revoked"))
        await db.commit()

    told, heard, questions = await _round(
        client, monkeypatch, {"covered": "current_time", "asked": "current_time"}, meanwhile,
    )
    assert questions == 1, "the grant covered one call, the person was asked about the other"
    assert heard == refused
    for call_id, answer in told.items():
        assert (CHANGED in answer) is (call_id in refused), f"{call_id}: {answer}"
        assert said is None or call_id not in refused or f"{CHANGED}{said}" in answer
    assert await _calls_used(db) == 1, "the second check counts nothing"


@pytest.mark.anyio
@needs_postgres
async def test_a_change_between_two_questions_holds_for_the_covered_call(
    client: AsyncClient, db: AsyncSession, monkeypatch: pytest.MonkeyPatch,
    backend: _Backend,  # noqa: F811 - the fixture
) -> None:
    """Each question waits for itself, so a round's wait is as long as all of them together."""
    await _grant_one_call(client)

    async def deny_before_the_second_answer(answered: int) -> None:
        if answered == 1:
            await _rule(db, "current_time", "deny", "The clock is closed now.")
            await db.commit()

    told, heard, questions = await _round(
        client, monkeypatch, dict.fromkeys(("covered", "first", "second"), "current_time"),
        deny_before_the_second_answer,
    )
    assert questions == 2
    assert heard == ["covered", "first", "second"], "the first answer came before the rule, the call would run after"
    assert all(f"{CHANGED}The clock is closed now." in answer for answer in told.values()), told


@pytest.mark.anyio
@needs_postgres
@pytest.mark.parametrize("lowered", [False, True], ids=["still-bypass", "bypass-ended-by-a-limit"])
async def test_a_call_under_bypass_asks_once_the_chat_is_no_longer_in_bypass(
    *, lowered: bool, fastapi_app: FastAPI, client: AsyncClient, db: AsyncSession, monkeypatch: pytest.MonkeyPatch,
    backend: _Backend, ceiling: list[str | None],  # noqa: F811 - the fixture
) -> None:
    """A lower limit pauses Bypass and leaves its grant active: the level decides, not the grant alone."""
    backend.put(_profile(max_level="bypass"))
    fastapi_app.state.agent_directory.invalidate()
    ceiling[0] = "bypass"
    made = await _bypass(client)
    assert made.status_code == 201, made.text
    await _reclassify(db, "destructive")
    await _rule(db, "get_available_tools", "approval_required", "Looking for tools needs your OK.")
    await db.commit()

    async def lower(_: int) -> None:
        if lowered:
            ceiling[0] = "auto"

    told, heard, questions = await _round(
        client, monkeypatch, {"covered": "current_time", "asked": "get_available_tools"}, lower, mode="bypass",
    )
    assert questions == 1, "only the rule asks under Bypass"
    assert heard == (["covered"] if lowered else [])
    assert (CHANGED in told["covered"]) is lowered, told
