"""Tool rules for admins: deny, "Ask first" or allow, per tenant and optionally per agent; audited (0.7.5).

An ``allow`` lifts the tool mode's question for read and write tools only (the gateway's
``tool_classes.permit``); one for every tool is refused. Rows that said ``allow`` before 0.7.5 changed nothing,
so the upgrade switched them off (``disabled_reason`` ``legacy_allow``); an admin switches one on again.
People's own rules are theirs (``/api/users/me/tool-rules``): the admin API neither lists nor changes them.

``llm_gateway_tool_rule`` lives in the gateway's database; here it is made in the test database, on the test's
connection, and goes with its rollback.
"""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy import select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette import status

from faden_backend.db.dao import audit_dao
from faden_backend.db.dao.rbac_dao import RbacDAO
from faden_backend.db.models.agents import Agent
from faden_backend.db.models.containers import AuditEvent
from faden_backend.db.models.users import User, current_active_user
from faden_backend.web.api.admin.governance import views

#: The gateway's table, as its migrations leave it (t00lc1a55 + t00lru1e5).
RULE_TABLE = """
CREATE TABLE llm_gateway_tool_rule (
    id uuid PRIMARY KEY, tenant_id varchar(128) NOT NULL, name varchar(256) NOT NULL,
    tool_pattern varchar(256) NOT NULL, action varchar(32) NOT NULL, message text NOT NULL,
    category varchar(64) NOT NULL, priority integer NOT NULL, enabled boolean NOT NULL,
    scope varchar(8) NOT NULL DEFAULT 'tenant', user_id varchar(128), agent_id varchar(128),
    disabled_reason varchar(32), created_by varchar(128), updated_by varchar(128),
    created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT ck_tool_rule_scope CHECK (scope IN ('tenant', 'user')),
    CONSTRAINT ck_tool_rule_user CHECK (
        (scope = 'user') = (user_id IS NOT NULL) AND (scope <> 'user' OR action IN ('deny', 'approval_required'))
    )
)"""

DENY = {
    "name": "No GitHub deletes", "tool_pattern": "mcp.github.delete_*", "action": "deny",
    "message": "Deleting on GitHub is not allowed here.", "priority": 10,
}
ROUTES = (
    ("GET", "/api/admin/governance/tool-rules", None),
    ("POST", "/api/admin/governance/tool-rules", DENY),
    ("PUT", f"/api/admin/governance/tool-rules/{uuid.uuid4()}", DENY),
    ("DELETE", f"/api/admin/governance/tool-rules/{uuid.uuid4()}", None),
)


@pytest.fixture
async def gateway_db(fastapi_app: FastAPI, dbsession: AsyncSession) -> AsyncIterator[AsyncSession]:
    await dbsession.execute(text(RULE_TABLE))
    saved = getattr(fastapi_app.state, "llm_graph_trace_session_factory", None)
    fastapi_app.state.llm_graph_trace_session_factory = async_sessionmaker(dbsession.bind, expire_on_commit=False)
    yield dbsession
    fastapi_app.state.llm_graph_trace_session_factory = saved


async def _user(fastapi_app: FastAPI, db: AsyncSession, *, superuser: bool) -> User:
    user = User(
        id=uuid.uuid4(), email=f"{uuid.uuid4().hex[:10]}@example.com", hashed_password="x",  # noqa: S106
        is_active=True, is_verified=True, is_superuser=superuser,
    )
    db.add(user)
    await db.flush()
    fastapi_app.dependency_overrides[current_active_user] = lambda: user
    return user


@pytest.fixture
async def admin(fastapi_app: FastAPI, dbsession: AsyncSession) -> AsyncIterator[User]:
    yield await _user(fastapi_app, dbsession, superuser=True)
    fastapi_app.dependency_overrides.pop(current_active_user, None)


@pytest.fixture
async def member(fastapi_app: FastAPI, dbsession: AsyncSession) -> AsyncIterator[User]:
    yield await _user(fastapi_app, dbsession, superuser=False)
    fastapi_app.dependency_overrides.pop(current_active_user, None)


async def _old_allow_rule(db: AsyncSession) -> str:
    """An allow rule as an earlier version saved it, after the 0.7.5 upgrade switched it off."""
    rule_id = uuid.uuid4()
    await db.execute(
        text(
            "INSERT INTO llm_gateway_tool_rule (id, tenant_id, name, tool_pattern, action, message, category, "
            "priority, enabled, disabled_reason) VALUES (:id, 'default', 'GitHub is fine', 'mcp.github.*', "
            "'allow', 'GitHub tools may run.', 'tool_rule', 5, false, 'legacy_allow')",
        ),
        {"id": rule_id},
    )
    return str(rule_id)


async def _persons_rule(db: AsyncSession) -> str:
    rule_id = uuid.uuid4()
    await db.execute(
        text(
            "INSERT INTO llm_gateway_tool_rule (id, tenant_id, name, tool_pattern, action, message, category, "
            "priority, enabled, scope, user_id) VALUES (:id, 'default', 'mine', 'web_*', 'deny', '', "
            "'user_tool_rule', 100, true, 'user', 'someone')",
        ),
        {"id": rule_id},
    )
    return str(rule_id)


async def _actions(db: AsyncSession) -> list[str]:
    rows = await db.execute(text("SELECT action FROM llm_gateway_tool_rule WHERE scope = 'tenant' ORDER BY priority"))
    return [r.action for r in rows]


async def _audit(db: AsyncSession, target_id: str) -> list[tuple[str, dict]]:
    rows = await db.execute(
        select(AuditEvent.action, AuditEvent.metadata_json).where(AuditEvent.target_id == target_id)
        .order_by(AuditEvent.seq),
    )
    return [(action, json.loads(meta)) for action, meta in rows]


@pytest.mark.parametrize(("method", "path", "body"), ROUTES, ids=[f"{m} {p.split('/')[-1]}" for m, p, _ in ROUTES])
async def test_every_route_is_for_admins_only(  # noqa: PLR0917 - fixtures and parameters
    client: AsyncClient, gateway_db: AsyncSession, member: User, method: str, path: str, body: dict | None,
) -> None:
    """F2: a signed-in user without the permission gets 403, every time."""
    r = await client.request(method, path, json=body)
    assert r.status_code == status.HTTP_403_FORBIDDEN, r.text


@pytest.mark.parametrize("action", ["deny", "approval_required", "allow"])
async def test_a_rule_denies_asks_first_or_allows(
    client: AsyncClient, gateway_db: AsyncSession, admin: User, action: str,
) -> None:
    r = await client.post("/api/admin/governance/tool-rules", json={**DENY, "action": action})
    assert r.status_code == status.HTTP_201_CREATED, r.text
    assert (r.json()["action"], r.json()["agent_id"], r.json()["created_by"]) == (action, None, str(admin.id))


@pytest.mark.parametrize("pattern", ["own-planner__add_task", "notebook__create_note", "own-planner__*"])
async def test_plugin_tool_names_are_rule_patterns(
    client: AsyncClient, gateway_db: AsyncSession, admin: User, pattern: str,
) -> None:
    """F10: plugin tools are named ``<plugin>__<tool>`` with hyphens; exact names and a plugin's glob pass."""
    r = await client.post("/api/admin/governance/tool-rules", json={**DENY, "tool_pattern": pattern})
    assert r.status_code == status.HTTP_201_CREATED, r.text
    assert r.json()["tool_pattern"] == pattern


async def test_an_allow_for_every_tool_is_refused_and_a_deny_for_every_tool_is_not(
    client: AsyncClient, gateway_db: AsyncSession, admin: User,
) -> None:
    r = await client.post("/api/admin/governance/tool-rules", json={**DENY, "tool_pattern": "*", "action": "allow"})
    assert r.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT, r.text
    assert "names the tools" in r.text
    r = await client.post("/api/admin/governance/tool-rules", json={**DENY, "tool_pattern": "*"})
    assert r.status_code == status.HTTP_201_CREATED, r.text


@pytest.mark.parametrize("pattern", ["read_[ab]", "a**b", "x" * 129, "read page", "web_?"])
async def test_a_bad_pattern_is_refused(
    client: AsyncClient, gateway_db: AsyncSession, admin: User, pattern: str,
) -> None:
    """F10: checked at the boundary, before anything is kept."""
    r = await client.post("/api/admin/governance/tool-rules", json={**DENY, "tool_pattern": pattern})
    assert r.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT, r.text
    assert await _actions(gateway_db) == []


async def _agent(db: AsyncSession, slug: str = "office", tenant: str = "default") -> Agent:
    agent = Agent(id=uuid.uuid4(), tenant_id=tenant, slug=slug, name=slug.title())
    db.add(agent)
    await db.flush()
    return agent


@pytest.mark.parametrize("named_by", ["slug", "id", "upper-case id"])
async def test_a_rule_for_one_agent_keeps_the_agents_id(
    client: AsyncClient, gateway_db: AsyncSession, admin: User, named_by: str,
) -> None:
    """The gateway matches an agent's rule by the agent's id in lower case (``Rule.applies``).

    A slug or an upper-case id is turned into it on save, so a deny saved by slug holds.
    """
    office = await _agent(gateway_db)
    ref = {"slug": "office", "id": str(office.id), "upper-case id": str(office.id).upper()}[named_by]
    r = await client.post("/api/admin/governance/tool-rules", json={**DENY, "agent_id": ref})
    assert r.status_code == status.HTTP_201_CREATED, r.text
    assert r.json()["agent_id"] == str(office.id)
    stored = (await gateway_db.execute(text("SELECT agent_id FROM llm_gateway_tool_rule"))).scalar_one()
    assert stored == str(office.id) == str(office.id).lower()
    changed = await client.put(f"/api/admin/governance/tool-rules/{r.json()['id']}", json={**DENY, "agent_id": "office"})
    assert changed.json()["agent_id"] == str(office.id)


async def test_a_rule_for_an_agent_the_tenant_has_not_is_refused(
    client: AsyncClient, gateway_db: AsyncSession, admin: User,
) -> None:
    """A rule bound to no real agent would match nothing: its deny would protect nothing."""
    await _agent(gateway_db, "office", tenant="other-tenant")
    for ref in ("desktop", "office", str(uuid.uuid4())):
        r = await client.post("/api/admin/governance/tool-rules", json={**DENY, "agent_id": ref})
        assert r.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT, r.text
        assert "No agent by that slug or ID" in r.text
    assert await _actions(gateway_db) == []


@pytest.mark.parametrize("pattern", ["*_*", "*e*", "*search", "we*"])
async def test_an_allow_for_nearly_every_tool_is_refused(
    client: AsyncClient, gateway_db: AsyncSession, admin: User, pattern: str,
) -> None:
    r = await client.post("/api/admin/governance/tool-rules", json={**DENY, "tool_pattern": pattern, "action": "allow"})
    assert r.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT, r.text
    assert "names the tools" in r.text
    assert await _actions(gateway_db) == []


@pytest.mark.parametrize("pattern", ["mcp*", "mcp.*", "mcp.git*"])
async def test_an_allow_for_the_tools_of_many_mcp_servers_is_refused(
    client: AsyncClient, gateway_db: AsyncSession, admin: User, pattern: str,
) -> None:
    """F10: ``mcp.*`` would lift the questions of every MCP server's tools; ``mcp.github.*`` names one server."""
    r = await client.post("/api/admin/governance/tool-rules", json={**DENY, "tool_pattern": pattern, "action": "allow"})
    assert r.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT, r.text
    assert "names the server" in r.text
    r = await client.post("/api/admin/governance/tool-rules",
                          json={**DENY, "tool_pattern": "mcp.github.*", "action": "allow"})
    assert r.status_code == status.HTTP_201_CREATED, r.text


async def test_no_admin_rule_class_or_seed_goes_where_peoples_own_rules_are_kept(
    client: AsyncClient, gateway_db: AsyncSession, admin: User,
) -> None:
    """F2: a tenant named ``user:<id>`` is refused before anything is read or written."""
    elsewhere = {"tenant_id": "user:42"}
    calls = [
        ("POST", "/api/admin/governance/tool-rules", {**DENY, **elsewhere}, None),
        ("PUT", f"/api/admin/governance/tool-rules/{uuid.uuid4()}", {**DENY, **elsewhere}, None),
        ("POST", "/api/admin/governance/tool-classes",
         {"tool_pattern": "web_search", "tool_class": "read", **elsewhere}, None),
        ("POST", "/api/admin/governance/tool-classes/defaults", None, elsewhere),
        ("POST", "/api/admin/governance/sdk-tools/accept",
         {"agent_id": "a1", "name": "update_plan", "tool_class": "write", **elsewhere}, None),
    ]
    for method, path, body, params in calls:
        r = await client.request(method, path, json=body, params=params)
        assert r.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT, f"{method} {path}: {r.text}"
        assert "never named user:" in r.text
    assert await _actions(gateway_db) == []


def commits_of(fastapi_app: FastAPI) -> list[str]:
    """Each commit on the gateway's database from now on (its session closed without one rolls back)."""
    committed: list[str] = []
    factory = fastapi_app.state.llm_graph_trace_session_factory

    def counting() -> AsyncSession:
        session = factory()
        commit = session.commit

        async def counted() -> None:
            committed.append("commit")
            await commit()

        session.commit = counted  # type: ignore[method-assign]
        return session

    fastapi_app.state.llm_graph_trace_session_factory = counting
    return committed


async def test_no_rule_change_goes_live_without_its_audit_entry(
    client: AsyncClient, fastapi_app: FastAPI, gateway_db: AsyncSession, admin: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """F11: the entry is written first; when it cannot be, the change is never committed."""
    made = (await client.post("/api/admin/governance/tool-rules", json=DENY)).json()
    committed = commits_of(fastapi_app)

    async def broken(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("audit trail down")

    monkeypatch.setattr(audit_dao.AuditDAO, "log", broken)
    with pytest.raises(RuntimeError):
        await client.post("/api/admin/governance/tool-rules", json={**DENY, "tool_pattern": "web_search"})
    with pytest.raises(RuntimeError):
        await client.put(f"/api/admin/governance/tool-rules/{made['id']}", json={**DENY, "action": "allow"})
    with pytest.raises(RuntimeError):
        await client.delete(f"/api/admin/governance/tool-rules/{made['id']}")
    assert committed == []


def failing_commits(
    fastapi_app: FastAPI, before: Callable[[AsyncSession], Awaitable[None]] | None = None,
    error: Exception | None = None,
) -> None:
    """Each commit on the gateway's database fails from now on, after *before* (which may undo the change).

    *error*: what the commit raises; by default an error the server returned.
    """
    factory = fastapi_app.state.llm_graph_trace_session_factory

    def failing() -> AsyncSession:
        session = factory()

        async def fail() -> None:
            if before is not None:
                await before(session)
            raise error or OperationalError("COMMIT", {}, Exception("could not serialize access"))

        session.commit = fail  # type: ignore[method-assign]
        return session

    fastapi_app.state.llm_graph_trace_session_factory = failing


#: Commit errors that lose the database's answer: the commit may have landed or may still land.
LOST_ANSWERS = [
    pytest.param(OSError("connection reset by peer"), id="socket"),
    pytest.param(
        OperationalError("COMMIT", {}, ConnectionError("connection lost"), connection_invalidated=True),
        id="connection-dropped",
    ),
]


async def _undo_web_search(session: AsyncSession) -> None:
    """The database did not take the change: the new rule is gone."""
    await session.execute(text("DELETE FROM llm_gateway_tool_rule WHERE tool_pattern = 'web_search'"))


async def _trail(db: AsyncSession, prefix: str) -> list[tuple[str, str, str]]:
    rows = await db.execute(
        select(AuditEvent.action, AuditEvent.result, AuditEvent.severity)
        .where(AuditEvent.action.startswith(prefix)).order_by(AuditEvent.seq),
    )
    return [(action, str(result), severity) for action, result, severity in rows]


async def test_a_change_whose_commit_failed_is_on_file_as_failed(
    client: AsyncClient, fastapi_app: FastAPI, gateway_db: AsyncSession, admin: User,
) -> None:
    """F11: the commit failed and the change is not in the database: a second entry says it failed."""
    failing_commits(fastapi_app, _undo_web_search)
    with pytest.raises(OperationalError):
        await client.post("/api/admin/governance/tool-rules", json={**DENY, "tool_pattern": "web_search"})
    assert await _actions(gateway_db) == []
    assert await _trail(gateway_db, "governance.tool_rule.create") == [
        ("governance.tool_rule.create", "allow", "normal"), ("governance.tool_rule.create.failed", "deny", "normal"),
    ]


@pytest.mark.parametrize("lost", LOST_ANSWERS)
async def test_a_change_whose_commit_answer_was_lost_is_on_file_as_unconfirmed(
    lost: Exception, client: AsyncClient, fastapi_app: FastAPI, gateway_db: AsyncSession, admin: User,
) -> None:
    """F11: the answer was lost and the change is not there yet; the commit may still land, so it is not known."""
    failing_commits(fastapi_app, _undo_web_search, error=lost)
    with pytest.raises(type(lost)):
        await client.post("/api/admin/governance/tool-rules", json={**DENY, "tool_pattern": "web_search"})
    assert await _trail(gateway_db, "governance.tool_rule.create") == [
        ("governance.tool_rule.create", "allow", "normal"),
        ("governance.tool_rule.create.unconfirmed", "deny", "high"),
    ]


@pytest.mark.parametrize("lost", LOST_ANSWERS)
async def test_a_change_that_holds_though_its_commit_answer_was_lost_stands(
    lost: Exception, client: AsyncClient, fastapi_app: FastAPI, gateway_db: AsyncSession, admin: User,
) -> None:
    """F11: the commit's answer was lost, yet the change is in the database: its entry stands alone."""
    made = (await client.post("/api/admin/governance/tool-rules", json=DENY)).json()
    failing_commits(fastapi_app, error=lost)
    r = await client.post("/api/admin/governance/tool-rules", json={**DENY, "tool_pattern": "web_search"})
    assert r.status_code == status.HTTP_201_CREATED, r.text
    r = await client.delete(f"/api/admin/governance/tool-rules/{made['id']}")
    assert r.status_code == status.HTTP_204_NO_CONTENT, r.text
    assert await _actions(gateway_db) == ["deny"], "the new rule is there, the deleted one gone"
    assert [a for a, _, _ in await _trail(gateway_db, "governance.tool_rule.")] == [
        "governance.tool_rule.create", "governance.tool_rule.create", "governance.tool_rule.delete",
    ]


async def test_a_change_whose_outcome_cannot_be_read_is_on_file_as_unconfirmed(
    client: AsyncClient, fastapi_app: FastAPI, gateway_db: AsyncSession, admin: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """F11: the commit failed and the database cannot be read either: the second entry says it is not known."""
    failing_commits(fastapi_app, _undo_web_search)

    async def unreadable(*_args: object) -> None:
        raise OperationalError("SELECT", {}, ConnectionError("connection lost"))

    monkeypatch.setattr(views, "_admin_rule", unreadable)
    with pytest.raises(OperationalError):
        await client.post("/api/admin/governance/tool-rules", json={**DENY, "tool_pattern": "web_search"})
    assert await _trail(gateway_db, "governance.tool_rule.create") == [
        ("governance.tool_rule.create", "allow", "normal"),
        ("governance.tool_rule.create.unconfirmed", "deny", "high"),
    ]


async def test_a_failed_entry_that_cannot_be_written_is_logged_as_an_error(  # noqa: PLR0917 - fixtures
    client: AsyncClient, fastapi_app: FastAPI, gateway_db: AsyncSession, admin: User,
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """ASVS 5.0 V16.3.4: the second entry fails too; that is logged at error level, not passed over."""
    failing_commits(fastapi_app, _undo_web_search)
    log = audit_dao.AuditDAO.log
    written: list[str] = []

    async def first_only(self: audit_dao.AuditDAO, **kwargs: Any) -> Any:
        if written:
            raise RuntimeError("audit trail down")
        written.append(kwargs["action"])
        return await log(self, **kwargs)

    monkeypatch.setattr(audit_dao.AuditDAO, "log", first_only)
    with caplog.at_level(logging.ERROR), pytest.raises(OperationalError):
        await client.post("/api/admin/governance/tool-rules", json={**DENY, "tool_pattern": "web_search"})
    assert written == ["governance.tool_rule.create"]
    assert any(
        r.levelno == logging.ERROR and "governance.tool_rule.create.failed" in r.getMessage()
        and "could not be written" in r.getMessage() for r in caplog.records
    ), [r.getMessage() for r in caplog.records]


async def test_a_role_with_the_permission_stays_in_this_servers_tenant(
    client: AsyncClient, gateway_db: AsyncSession, member: User, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """F2: whoever holds ``governance.tools`` without being a superuser cannot reach another tenant's rules."""

    async def holds(_self: RbacDAO, _user_id: uuid.UUID, resource: str, _action: str) -> bool:
        return resource == "governance.tools"

    monkeypatch.setattr(RbacDAO, "has_permission", holds)
    r = await client.get("/api/admin/governance/tool-rules", params={"tenant_id": "other-tenant"})
    assert r.status_code == status.HTTP_403_FORBIDDEN, r.text
    r = await client.post("/api/admin/governance/tool-rules", json={**DENY, "tenant_id": "other-tenant"})
    assert r.status_code == status.HTTP_403_FORBIDDEN, r.text
    r = await client.get("/api/admin/governance/tool-classes", params={"tenant_id": "other-tenant"})
    assert r.status_code == status.HTTP_403_FORBIDDEN, r.text
    r = await client.post("/api/admin/governance/tool-rules", json=DENY)
    assert r.status_code == status.HTTP_201_CREATED, r.text


async def test_a_rule_change_is_audited_with_old_and_new(
    client: AsyncClient, gateway_db: AsyncSession, admin: User,
) -> None:
    """F11: create, change and delete each leave an entry: who, the tenant, the row before and after."""
    made = (await client.post("/api/admin/governance/tool-rules", json=DENY)).json()
    changed = await client.put(f"/api/admin/governance/tool-rules/{made['id']}", json={**DENY, "action": "allow"})
    assert changed.status_code == status.HTTP_200_OK, changed.text
    gone = await client.delete(f"/api/admin/governance/tool-rules/{made['id']}")
    assert gone.status_code == status.HTTP_204_NO_CONTENT, gone.text

    entries = await _audit(gateway_db, made["id"])
    assert [a for a, _ in entries] == [
        "governance.tool_rule.create", "governance.tool_rule.update", "governance.tool_rule.delete",
    ]
    assert entries[0][1]["old"] is None and entries[0][1]["new"]["action"] == "deny"
    assert (entries[1][1]["old"]["action"], entries[1][1]["new"]["action"]) == ("deny", "allow")
    assert entries[2][1]["new"] is None and entries[2][1]["tenant_id"] == "default"


async def test_an_old_allow_rule_is_listed_as_switched_off_and_can_be_switched_on(
    client: AsyncClient, gateway_db: AsyncSession, admin: User,
) -> None:
    rule_id = await _old_allow_rule(gateway_db)
    await client.post("/api/admin/governance/tool-rules", json=DENY)
    listed = (await client.get("/api/admin/governance/tool-rules")).json()["data"]
    assert [(x["action"], x["enabled"], x["disabled_reason"]) for x in listed] == [
        ("allow", False, "legacy_allow"), ("deny", True, None),
    ]
    r = await client.put(
        f"/api/admin/governance/tool-rules/{rule_id}",
        json={**DENY, "tool_pattern": "mcp.github.*", "action": "allow", "enabled": True},
    )
    assert r.status_code == status.HTTP_200_OK, r.text
    assert (r.json()["enabled"], r.json()["disabled_reason"]) == (True, None)


async def test_a_persons_own_rule_is_not_the_admin_apis(
    client: AsyncClient, gateway_db: AsyncSession, admin: User,
) -> None:
    rule_id = await _persons_rule(gateway_db)
    assert (await client.get("/api/admin/governance/tool-rules")).json()["data"] == []
    r = await client.put(f"/api/admin/governance/tool-rules/{rule_id}", json=DENY)
    assert r.status_code == status.HTTP_404_NOT_FOUND, r.text
    r = await client.delete(f"/api/admin/governance/tool-rules/{rule_id}")
    assert r.status_code == status.HTTP_404_NOT_FOUND, r.text
