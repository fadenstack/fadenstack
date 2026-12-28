"""A reply that is tried again asks before a tool runs, as the first try does.

The page that tries again reads the gateway's events (``X-Faden-Events``). Without them nobody can be asked, and a
tool that needs the person's OK is refused.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable

import jwt
import pytest
from fastapi import FastAPI
from httpx import AsyncClient, Response
from sqlalchemy.ext.asyncio import AsyncSession

from faden_gateway.db.models.gateway import ToolRule
from faden_gateway.services.gateway import governance as gov
from tests.test_call_ids import _one_round
from tests.test_chat_turns import _stored, _turns
from tests.test_gateway_knowledge_tools import _call, _Knowledge, _Model, _say
from tests.test_gateway_pipeline_combined import TEST_JWT_SECRET
from tests.test_tool_modes import EVENTS, _classify, _clean, _faden, _headers, _setup  # noqa: F401 - _clean: the fixture

#: Answers one approval that waits, given its id.
Answer = Callable[[str], Awaitable[None]]


@pytest.fixture
async def chat(fastapi_app: FastAPI, db_session: AsyncSession) -> uuid.UUID:
    """A chat whose last reply failed, and whose ``knowledge_search`` is a writing tool: Ask asks about it."""
    sid = await _setup(fastapi_app, db_session)
    await _classify(db_session, "knowledge_search", "write")
    await _stored(db_session, sid, ("user", "When is the launch?", "complete"), ("assistant", "", "failed"))
    return sid


async def _try_again(
    client: AsyncClient, db: AsyncSession, chat: uuid.UUID, answer: Answer | None = None, **headers: str,
) -> Response:
    """Tries the chat's last reply again, with *answer* called for each approval that waits."""
    async def person() -> None:
        while answer is not None:
            for approval_id in gov.approvals.waiting():
                await answer(approval_id)
            await asyncio.sleep(0.01)

    failed = (await _turns(db, chat))[-1]
    answering = asyncio.create_task(person())
    try:
        r = await asyncio.wait_for(client.post(
            f"/v1/sessions/{chat}/turns/{failed.id}/retry", headers=_headers(**headers), json={},
        ), 10)
    finally:
        answering.cancel()
    assert r.status_code == 200, r.text
    return r


def _answers(client: AsyncClient, *approved: bool) -> Answer:
    """The person's answers, one after the other."""
    left = list(approved)

    async def answer(approval_id: str) -> None:
        r = await client.post(f"/v1/approvals/{approval_id}", headers=_headers(), json={"approved": left.pop(0)})
        assert r.status_code == 200, r.text

    return answer


@pytest.mark.anyio
@pytest.mark.parametrize("approved", [True, False], ids=["approved", "declined"])
async def test_the_person_is_asked_and_their_answer_decides(
    *, approved: bool, chat: uuid.UUID, client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    knowledge = _Knowledge(monkeypatch)
    model = _Model(monkeypatch, _call("knowledge_search", {"query": "launch"}), _say("Done."))

    r = await _try_again(client, db_session, chat, _answers(client, approved), **EVENTS)

    asked = [e["value"] for e in _faden(r.text) if e.get("name") == "faden.approval_required"]
    assert [a["toolCallName"] for a in asked] == ["knowledge_search"]
    assert len(knowledge.searches) == (1 if approved else 0)
    assert ("The user declined." in model.sent[1]["messages"][-1]["content"]) is not approved
    reply = (await _turns(db_session, chat))[-1]
    assert (reply.content, reply.status) == ("Done.", "complete")


@pytest.mark.anyio
async def test_a_client_that_cannot_ask_is_refused_the_tool(
    chat: uuid.UUID, client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    knowledge = _Knowledge(monkeypatch)
    model = _Model(monkeypatch, _call("knowledge_search", {"query": "launch"}), _say("Done."))

    r = await _try_again(client, db_session, chat)

    assert _faden(r.text) == [] and knowledge.searches == []
    assert "could not be asked for here" in model.sent[1]["messages"][-1]["content"]


@pytest.mark.anyio
async def test_each_call_of_a_round_takes_its_own_answer(
    chat: uuid.UUID, client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two calls the model gave one id: an OK for the first does not run the second."""
    knowledge = _Knowledge(monkeypatch)
    _one_round(monkeypatch, "call_x", ("knowledge_search", {"query": "alpha"}), ("knowledge_search", {"query": "beta"}))

    r = await _try_again(client, db_session, chat, _answers(client, True, False), **EVENTS)

    asked = [e["value"]["toolCallId"] for e in _faden(r.text) if e.get("name") == "faden.approval_required"]
    assert len(set(asked)) == 2
    assert [s["query"] for s in knowledge.searches] == ["alpha"]


@pytest.mark.anyio
async def test_a_rule_added_while_the_person_is_asked_holds(
    chat: uuid.UUID, client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ASVS 5.0 V8.3.2: what an administrator changes applies at once, to a call that was approved too."""
    knowledge = _Knowledge(monkeypatch)
    model = _Model(monkeypatch, _call("knowledge_search", {"query": "launch"}), _say("Done."))
    approve = _answers(client, True)

    async def closed_first(approval_id: str) -> None:
        db_session.add(ToolRule(tenant_id="tenant-a", name="closed", tool_pattern="knowledge_*", action="deny",
                                message="Searching is closed.", category="tool_rule", priority=10, enabled=True))
        await db_session.flush()
        await approve(approval_id)

    r = await _try_again(client, db_session, chat, closed_first, **EVENTS)

    assert knowledge.searches == []
    told = (
        "The tool policy changed before this call ran: Searching is closed. "
        '(rule "knowledge_*", set by your administrator)'
    )
    assert told in model.sent[1]["messages"][-1]["content"]
    assert any(e.get("name") == "faden.tool_denied" and e["value"]["message"] == told for e in _faden(r.text))


@pytest.mark.anyio
async def test_only_the_person_who_tried_again_can_answer(
    chat: uuid.UUID, client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ASVS 5.0 V8.2.2: another user of the tenant, and the same user id in another tenant, get a 404."""
    knowledge = _Knowledge(monkeypatch)
    _Model(monkeypatch, _call("knowledge_search", {"query": "launch"}), _say("Done."))
    decline = _answers(client, False)
    strangers: list[int] = []

    async def strangers_first(approval_id: str) -> None:
        for sub, tenant in (("user-2", "tenant-a"), ("user-1", "tenant-b")):
            token = jwt.encode({"sub": sub, "tenant_id": tenant}, TEST_JWT_SECRET, algorithm="HS256")
            r = await client.post(f"/v1/approvals/{approval_id}", headers={"Authorization": f"Bearer {token}"},
                                  json={"approved": True})
            strangers.append(r.status_code)
        await decline(approval_id)

    await _try_again(client, db_session, chat, strangers_first, **EVENTS)

    assert strangers == [404, 404]
    assert knowledge.searches == [], "the owner declined"
