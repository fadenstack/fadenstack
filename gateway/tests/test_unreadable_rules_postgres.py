"""Owner decision, 28 Dec 2026, on Postgres: while the tool rules cannot be read, a call asks, and says so.

A statement that fails aborts a Postgres transaction. Each read of the rules runs in a savepoint of the
request's session (``GatewayService._read_rules``), so the session reads and writes on: a tool round of a chat
with a session id, an agent's chat and the host-command check all ask, and the decision record says the rules
were unreadable (ASVS 5.0 V16.5.2, V16.5.3). SQLite in the other tests does not abort a transaction on a failed statement, so
these need Postgres (``FADEN_TEST_GATEWAY_DSN``).
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from faden_gateway.db.dao.gateway_dao import GatewayDAO
from faden_gateway.db.models.gateway import ChatSession, PolicyDecisionRecord, ToolClassification
from faden_gateway.services.gateway import governance as gov
from faden_gateway.services.gateway import tool_classes
from tests.test_agent_routes import _Backend, _profile, backend  # noqa: F401 - backend: the fixture
from tests.test_gateway_knowledge_tools import _call, _Model, _say
from tests.test_gateway_pipeline_combined import ALIAS
from tests.test_governance import EVENTS, _faden, _headers
from tests.test_grant_limits import _seed_tool_model
from tests.test_grants import (  # noqa: F401 - db_session and _fresh_rules: the fixtures
    UPDATE_PAGE,
    _auth,
    _fresh_rules,
    _seed,
    db_session,
    needs_postgres,
)

UNREADABLE = "tool_rules:unavailable"


@pytest.fixture
def unreadable(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Every read of the tool rules runs a statement that fails on the request's session; how many ran."""
    reads: list[int] = []

    async def failing(session: AsyncSession, *_args: object, **_kwargs: object) -> tuple[gov.Rule, ...]:
        reads.append(1)
        await session.execute(text("SELECT 1 / 0"))  # fails, and aborts the transaction it runs in
        raise AssertionError("unreachable")

    monkeypatch.setattr(gov.tool_rules, "for_tenant", failing)
    return reads


@pytest.fixture
def classes_unreadable(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Every read of the tool classes runs a statement that fails on the request's session; how many ran."""
    reads: list[int] = []

    async def failing(session: AsyncSession, *_args: object, **_kwargs: object) -> tool_classes.TenantRules:
        reads.append(1)
        await session.execute(text("SELECT 1 / 0"))  # fails, and aborts the transaction it runs in
        raise AssertionError("unreachable")

    monkeypatch.setattr(tool_classes.class_rules, "for_tenant", failing)
    return reads


async def _unreadable_records(db: AsyncSession) -> list[PolicyDecisionRecord]:
    return list((await db.execute(
        select(PolicyDecisionRecord).where(PolicyDecisionRecord.policy_id == UNREADABLE),
    )).scalars().all())


@pytest.mark.anyio
@needs_postgres
async def test_a_tool_round_of_a_chat_with_a_session_asks_while_the_rules_cannot_be_read(
    fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession,  # noqa: F811 - the fixture
    monkeypatch: pytest.MonkeyPatch, unreadable: list[int],
) -> None:
    """In Auto the writing tool ``current_time`` runs unasked; with the rules unreadable it asks, and says why.

    The tool round reads the rules again, then the chat's tool mode (its session's setting): before the
    savepoint that read met the aborted transaction, and the request ended with an error, the person unasked.
    """
    await _seed_tool_model(fastapi_app, db_session)
    await db_session.execute(delete(ToolClassification))
    db_session.add(ToolClassification(
        tenant_id="tenant-a", tool_pattern="current_time", tool_class="write", priority=10, open_world=False,
    ))
    chat = ChatSession(tenant_id="tenant-a", user_id="user-1", title="t")
    db_session.add(chat)
    await db_session.commit()
    chat_id = chat.id  # the app shares this session: what it holds may be expired by the request
    policy_reads: list[uuid.UUID] = []
    read_policy = GatewayDAO.get_session_execution_policy

    async def counted(self: GatewayDAO, session_id: uuid.UUID) -> Any:
        policy_reads.append(session_id)
        return await read_policy(self, session_id)

    monkeypatch.setattr(GatewayDAO, "get_session_execution_policy", counted)
    model = _Model(monkeypatch, _call("current_time", {}), _say("Done."))

    async def person() -> list[str]:
        """Approve each call that waits, for 5 s; the ones approved."""
        answered: list[str] = []
        for _ in range(500):
            for approval_id in [a for a in gov.approvals.waiting() if a not in answered]:
                answered.append(approval_id)
                r = await client.post(f"/v1/approvals/{approval_id}", headers=_headers(), json={"approved": True})
                assert r.status_code == 200, r.text
            await asyncio.sleep(0.01)
            if answered and not gov.approvals.waiting():
                break
        return answered

    try:
        ask = client.post("/v1/chat/completions", headers=_headers(**EVENTS, **{"X-Faden-Tool-Mode": "auto"}), json={
            "model": ALIAS, "stream": True, "session_id": str(chat_id),
            "messages": [{"role": "user", "content": "What time is it?"}],
        })
        r, asked = await asyncio.gather(ask, person())
        assert r.status_code == 200, r.text
        assert len(unreadable) >= 2, "read at the start and again on the tool round"
        assert policy_reads.count(chat_id) >= 2, "the tool round read the chat's tool mode after the failed read"
        assert len(asked) == 1, "the person was asked about the call"
        marks = [e["value"] for e in _faden(r.text) if e.get("name") == "faden.approval_required"]
        assert [m["decidedBy"] for m in marks] == [{"kind": "unavailable"}]
        assert "could not be read" in marks[0]["message"]
        [result] = [m["content"] for m in model.sent[-1]["messages"] if m.get("role") == "tool"]
        assert "did not run" not in str(result) and "not allowed" not in str(result), result
        records = await _unreadable_records(db_session)
        assert records, "the record says the rules were unreadable"
        assert {(rec.category, rec.tool_id) for rec in records} == {("unavailable", "current_time")}
    finally:
        await db_session.rollback()
        await db_session.execute(delete(ChatSession).where(ChatSession.id == chat_id))
        await db_session.execute(delete(ToolClassification))
        await db_session.commit()


@pytest.mark.anyio
@needs_postgres
async def test_the_host_command_check_asks_while_the_rules_cannot_be_read(
    client: AsyncClient, db_session: AsyncSession, unreadable: list[int],  # noqa: F811 - the fixture
    backend: _Backend, fastapi_app: FastAPI,  # noqa: F811 - the fixture
) -> None:
    """A write command runs unasked in Auto; with the rules unreadable the check says ask, and records why.

    The route records the verdict on the request's session: before the savepoint that write met the aborted
    transaction, and the check ended with a server error.
    """
    await _seed(db_session)
    schema = "a" * 64
    backend.put(_profile(host_tool_contract=({"name": "nc_actions_undo", "risk": "write", "schema_sha256": schema},)))
    fastapi_app.state.agent_directory.invalidate()
    r = await client.post("/v1/agents/eplan-assistant/tools/check", headers=_auth(), json={
        "name": "nc_actions_undo", "arguments": {"action_id": "a1"}, "tool_mode": "auto", "origin": "user_history",
        "phase": "prepare", "schema_sha256": schema,
    })
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["decision"] == "ask"
    assert "could not be read" in body["message"]
    assert unreadable, "the rules were read, and the read failed"
    [record] = await _unreadable_records(db_session)
    assert (record.category, record.tool_id, record.outcome) == ("unavailable", "nc_actions_undo", "approval_required")
    assert body["decision_id"] == str(record.id)


@pytest.mark.anyio
@needs_postgres
@pytest.mark.parametrize("accepting", [False, True], ids=["sdk-accepts-off", "sdk-accepts-on"])
async def test_an_agents_chat_asks_while_the_tool_classes_cannot_be_read(  # noqa: PLR0917 - fixtures
    accepting: bool, fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession,  # noqa: F811, FBT001
    monkeypatch: pytest.MonkeyPatch, backend: _Backend, classes_unreadable: list[int],  # noqa: F811
) -> None:
    """In Auto the agent's write tool runs unasked; with the tool classes unreadable it asks, and says why.

    The agent's route read the classes for the SDK tools an admin accepted before the pipeline, outside the
    savepoint: the failed read ended the request with a server error, the person unasked and nothing on file.
    It reads them only while an accept counts (not in 0.7.5), and then through the savepoint.
    """
    monkeypatch.setattr(tool_classes, "SDK_ACCEPTED_COUNTS", accepting)
    await _seed(db_session)
    backend.put(_profile(host_tool_contract=({"name": "update_page", "risk": "write"},)))
    fastapi_app.state.agent_directory.invalidate()
    _Model(monkeypatch, _call("update_page", {"page": 3}))
    r = await client.post("/v1/agents/eplan-assistant/chat/completions", json={
        "model": "x", "stream": True, "tools": [UPDATE_PAGE], "messages": [{"role": "user", "content": "Fix it."}],
    }, headers={**_auth(), "X-Faden-Tool-Mode": "auto", **EVENTS})
    assert r.status_code == 200, r.text
    assert classes_unreadable, "the classes were read, and the read failed"
    marks = [e["value"] for e in _faden(r.text) if e.get("name") == "faden.approval_required"]
    assert [m["decidedBy"] for m in marks] == [{"kind": "unavailable"}]
    assert "could not be read" in marks[0]["message"]
    [record] = await _unreadable_records(db_session)
    assert (record.category, record.tool_id) == ("unavailable", "update_page")
