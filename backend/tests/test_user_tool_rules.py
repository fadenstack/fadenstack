"""A person's own tool rules: ask first or switch off, never allow; only their own; audited (0.7.5, F6)."""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy import select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette import status

from faden_backend.db.dao import audit_dao
from faden_backend.db.models.agents import Agent, AgentMember
from faden_backend.db.models.containers import AuditEvent
from faden_backend.db.models.users import User, current_active_user
from tests.test_governance_tool_rules import RULE_TABLE, commits_of, failing_commits

URL = "/api/users/me/tool-rules"


@pytest.fixture
async def gateway_db(fastapi_app: FastAPI, dbsession: AsyncSession) -> AsyncIterator[AsyncSession]:
    await dbsession.execute(text(RULE_TABLE))
    saved = getattr(fastapi_app.state, "llm_graph_trace_session_factory", None)
    fastapi_app.state.llm_graph_trace_session_factory = async_sessionmaker(dbsession.bind, expire_on_commit=False)
    yield dbsession
    fastapi_app.state.llm_graph_trace_session_factory = saved


async def _sign_in(fastapi_app: FastAPI, db: AsyncSession) -> User:
    user = User(
        id=uuid.uuid4(), email=f"{uuid.uuid4().hex[:10]}@example.com", hashed_password="x",  # noqa: S106
        is_active=True, is_verified=True, is_superuser=False,
    )
    db.add(user)
    await db.flush()
    fastapi_app.dependency_overrides[current_active_user] = lambda: user
    return user


@pytest.fixture
async def person(fastapi_app: FastAPI, dbsession: AsyncSession) -> AsyncIterator[User]:
    yield await _sign_in(fastapi_app, dbsession)
    fastapi_app.dependency_overrides.pop(current_active_user, None)


@pytest.mark.parametrize("action", ["deny", "approval_required"])
async def test_a_person_adds_a_rule_of_their_own(
    client: AsyncClient, gateway_db: AsyncSession, person: User, action: str,
) -> None:
    r = await client.post(URL, json={"tool_pattern": "own-planner__*", "action": action})
    assert r.status_code == status.HTTP_201_CREATED, r.text
    row = (await gateway_db.execute(text("SELECT scope, user_id, action, tenant_id FROM llm_gateway_tool_rule"))).one()
    assert tuple(row) == ("user", str(person.id), action, f"user:{person.id}"), "whose it is comes from the sign-in"
    assert [x["tool_pattern"] for x in (await client.get(URL)).json()["data"]] == ["own-planner__*"]


async def test_a_person_cannot_allow_a_tool(client: AsyncClient, gateway_db: AsyncSession, person: User) -> None:
    """F6: a person's rule only tightens; the server refuses an allow."""
    r = await client.post(URL, json={"tool_pattern": "web_search", "action": "allow"})
    assert r.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT, r.text
    assert "only an administrator" in r.text
    assert (await gateway_db.execute(text("SELECT count(*) FROM llm_gateway_tool_rule"))).scalar_one() == 0


async def test_a_body_cannot_name_another_person(client: AsyncClient, gateway_db: AsyncSession, person: User) -> None:
    r = await client.post(URL, json={"tool_pattern": "web_*", "action": "deny", "user_id": "someone-else"})
    assert r.status_code == status.HTTP_201_CREATED, r.text
    owner = (await gateway_db.execute(text("SELECT user_id FROM llm_gateway_tool_rule"))).scalar_one()
    assert owner == str(person.id)


async def test_a_person_sees_and_removes_only_their_own(
    client: AsyncClient, fastapi_app: FastAPI, gateway_db: AsyncSession, person: User,
) -> None:
    mine = (await client.post(URL, json={"tool_pattern": "web_*", "action": "deny"})).json()
    other = await _sign_in(fastapi_app, gateway_db)
    assert (await client.get(URL)).json()["data"] == [], f"{other.id} sees none of another person's rules"
    r = await client.delete(f"{URL}/{mine['id']}")
    assert r.status_code == status.HTTP_404_NOT_FOUND, r.text

    fastapi_app.dependency_overrides[current_active_user] = lambda: person
    r = await client.delete(f"{URL}/{mine['id']}")
    assert r.status_code == status.HTTP_204_NO_CONTENT, r.text
    entries = [
        (a, json.loads(m)) for a, m in await gateway_db.execute(
            select(AuditEvent.action, AuditEvent.metadata_json).where(AuditEvent.target_id == mine["id"])
            .order_by(AuditEvent.seq),
        )
    ]
    assert [a for a, _ in entries] == ["governance.user_tool_rule.create", "governance.user_tool_rule.delete"]
    assert entries[0][1]["user_id"] == str(person.id)


async def _agent(db: AsyncSession, slug: str, *, maintainer: User | None = None) -> Agent:
    agent = Agent(id=uuid.uuid4(), tenant_id="default", slug=slug, name=slug.title())
    db.add(agent)
    await db.flush()
    if maintainer is not None:
        db.add(AgentMember(agent_id=agent.id, user_id=maintainer.id))
        await db.flush()
    return agent


async def test_a_persons_rule_for_one_agent_keeps_the_agents_id(
    client: AsyncClient, gateway_db: AsyncSession, person: User,
) -> None:
    """By slug or id; kept as the agent's id in lower case, as the gateway compares it."""
    office = await _agent(gateway_db, "office", maintainer=person)
    for ref in ("office", str(office.id).upper()):
        r = await client.post(URL, json={"tool_pattern": "web_*", "action": "deny", "agent_id": ref})
        assert r.status_code == status.HTTP_201_CREATED, r.text
        assert r.json()["agent_id"] == str(office.id)


async def test_a_persons_rule_for_an_agent_they_do_not_use_is_refused(
    client: AsyncClient, gateway_db: AsyncSession, person: User,
) -> None:
    """One that does not exist and one they may not use are refused alike."""
    await _agent(gateway_db, "finance")
    for ref in ("finance", "nowhere", str(uuid.uuid4())):
        r = await client.post(URL, json={"tool_pattern": "web_*", "action": "deny", "agent_id": ref})
        assert r.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT, r.text
        assert "No agent you use" in r.text
    assert (await gateway_db.execute(text("SELECT count(*) FROM llm_gateway_tool_rule"))).scalar_one() == 0


async def test_a_persons_rule_is_not_committed_without_its_audit_entry(
    client: AsyncClient, fastapi_app: FastAPI, gateway_db: AsyncSession, person: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """F11: the entry first; when it cannot be written, the change is never committed."""
    mine = (await client.post(URL, json={"tool_pattern": "web_*", "action": "deny"})).json()
    committed = commits_of(fastapi_app)

    async def broken(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("audit trail down")

    monkeypatch.setattr(audit_dao.AuditDAO, "log", broken)
    with pytest.raises(RuntimeError):
        await client.post(URL, json={"tool_pattern": "send_*", "action": "deny"})
    with pytest.raises(RuntimeError):
        await client.delete(f"{URL}/{mine['id']}")
    assert committed == []


async def test_a_persons_rule_whose_commit_failed_is_on_file_as_failed(
    client: AsyncClient, fastapi_app: FastAPI, gateway_db: AsyncSession, person: User,
) -> None:
    """F11, as for the admins' rules: after a failed commit the rule is read back, and the trail says what holds."""
    failing_commits(fastapi_app, error=OSError("connection reset by peer"))  # the answer is lost
    kept = await client.post(URL, json={"tool_pattern": "web_*", "action": "deny"})
    assert kept.status_code == status.HTTP_201_CREATED, "the commit's answer was lost; the rule holds"

    async def undo(session: AsyncSession) -> None:
        await session.execute(text("DELETE FROM llm_gateway_tool_rule WHERE tool_pattern = 'send_*'"))

    failing_commits(fastapi_app, undo)
    with pytest.raises(OperationalError):
        await client.post(URL, json={"tool_pattern": "send_*", "action": "deny"})
    rows = await gateway_db.execute(
        select(AuditEvent.action, AuditEvent.result)
        .where(AuditEvent.action.startswith("governance.user_tool_rule.")).order_by(AuditEvent.seq),
    )
    assert [(a, str(r)) for a, r in rows] == [
        ("governance.user_tool_rule.create", "allow"),
        ("governance.user_tool_rule.create", "allow"),
        ("governance.user_tool_rule.create.failed", "deny"),
    ]


async def test_an_admins_rule_is_not_a_persons_to_remove(
    client: AsyncClient, gateway_db: AsyncSession, person: User,
) -> None:
    rule_id = uuid.uuid4()
    await gateway_db.execute(text(
        "INSERT INTO llm_gateway_tool_rule (id, tenant_id, name, tool_pattern, action, message, category, priority, "
        "enabled) VALUES (:id, 'default', 'admin', 'web_*', 'deny', 'No.', 'tool_rule', 10, true)",
    ), {"id": rule_id})
    r = await client.delete(f"{URL}/{rule_id}")
    assert r.status_code == status.HTTP_404_NOT_FOUND, r.text
