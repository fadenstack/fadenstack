"""LLM Calls is for administrators and auditors, and names an agent or a team only when k people hold it.

The owner's rule: the charts are there for administrators and auditors, not for other users, and privacy
holds for them too. Nobody is named (``calls_service.py``), and an agent granted to one person, or a team of
two, would single out their calls (``calls_people.py``; GDPR Art. 5(1)(c), 25(2)).
"""

from __future__ import annotations

import uuid
from typing import Any
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from faden_backend.db.dao.rbac_dao import RbacDAO
from faden_backend.db.models.agents import Agent, AgentGrant, PrincipalType
from faden_backend.db.models.groups import Group, UserGroup
from faden_backend.db.models.system_settings import SystemSettingValue
from faden_backend.db.models.users import User, current_active_user
from faden_backend.services.llm import calls_people
from faden_backend.services.llm.calls_service import LLMCallsService
from faden_backend.web.api.llm.dependencies import get_llm_calls_service
from tests.test_agents import MIGRATIONS, _migration
from tests.test_llm_calls_api import ROW_IDS, _call, _factory, _window, gateway  # noqa: F401

pytestmark = pytest.mark.anyio()


async def _person(db: AsyncSession, *, active: bool = True, team: Group | None = None) -> User:
    user = User(
        id=uuid.uuid4(),
        email=f"p{uuid.uuid4().hex[:10]}@example.com",
        hashed_password="x",  # noqa: S106
        is_active=active,
        is_verified=True,
        is_superuser=False,
        usage_group_id=team.id if team else None,
    )
    db.add(user)
    await db.flush()
    return user


async def _agent(db: AsyncSession, *people: User, team: Group | None = None) -> Agent:
    agent = Agent(slug=f"a{uuid.uuid4().hex[:10]}", name="Agent")
    db.add(agent)
    await db.flush()
    for person in people:
        db.add(AgentGrant(agent_id=agent.id, principal_type=PrincipalType.USER, principal_id=person.id))
    if team is not None:
        db.add(AgentGrant(agent_id=agent.id, principal_type=PrincipalType.GROUP, principal_id=team.id))
    await db.flush()
    return agent


async def _team(db: AsyncSession, *members: User) -> Group:
    team = Group(name=f"team-{uuid.uuid4().hex[:10]}")
    db.add(team)
    await db.flush()
    for member in members:
        db.add(UserGroup(user_id=member.id, group_id=team.id))
    await db.flush()
    return team


# -- who opens LLM Calls ---------------------------------------------------------------------------------


async def test_admin_and_auditor_hold_the_permission_operator_and_viewer_do_not(dbsession: AsyncSession) -> None:
    rbac = RbacDAO(dbsession)
    await rbac.seed_defaults()
    held = {}
    for name in ("admin", "auditor", "operator", "viewer", "default_user"):
        role = await rbac.get_role_by_name(name)
        assert role is not None
        person = await _person(dbsession)
        await rbac.assign_role(person.id, role.id)
        await dbsession.flush()
        held[name] = await rbac.has_permission(person.id, "llm.graph", "read")
    assert held == {"admin": True, "auditor": True, "operator": False, "viewer": False, "default_user": False}


@pytest.mark.parametrize(("role", "status"), [("operator", 403), ("viewer", 403), ("auditor", 200)])
async def test_the_calls_route_answers_by_role(
    role: str, status: int, client: AsyncClient, fastapi_app: FastAPI, dbsession: AsyncSession,
) -> None:
    rbac = RbacDAO(dbsession)
    await rbac.seed_defaults()
    found = await rbac.get_role_by_name(role)
    assert found is not None
    person = await _person(dbsession)
    await rbac.assign_role(person.id, found.id)
    await dbsession.flush()
    fastapi_app.dependency_overrides[current_active_user] = lambda: person
    fastapi_app.dependency_overrides[get_llm_calls_service] = lambda: LLMCallsService(None)
    for route in ("list_llm_calls", "list_llm_turns", "get_llm_call_stats", "get_llm_routing", "get_graph_topology"):
        answer = await client.get(fastapi_app.url_path_for(route))
        assert answer.status_code == status, (route, answer.text)


async def test_the_migration_takes_the_permission_from_built_in_operator_and_viewer_only(
    dbsession: AsyncSession,
) -> None:
    """As an install from before: operator and viewer hold it. A role the organisation made keeps it."""
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    migration = _migration(MIGRATIONS / "2026-12-22-21-00_c4llr0l.py", "c4llr0l")
    assert migration.revision == "c4llr0l"
    rbac = RbacDAO(dbsession)
    await rbac.seed_defaults()
    known = {(p.resource, p.action): p.id for p in await rbac.list_permissions()}
    graph = known[("llm.graph", "read")]
    own = await rbac.create_role(f"charts-{uuid.uuid4().hex[:6]}", None, [graph])
    for name in ("operator", "viewer"):
        role = await rbac.get_role_by_name(name)
        assert role is not None
        await dbsession.execute(
            text("INSERT INTO role_permissions (role_id, permission_id) VALUES (:r, :p)"),
            {"r": role.id, "p": graph},
        )
    await dbsession.flush()

    async def holders() -> set[str]:
        rows = await dbsession.execute(
            text(
                "SELECT r.name FROM role_permissions rp JOIN roles r ON r.id = rp.role_id"
                " WHERE rp.permission_id = :p",
            ),
            {"p": graph},
        )
        return set(rows.scalars())

    assert {"operator", "viewer", own.name} <= await holders()

    def run(sync_conn: Any) -> None:
        with Operations.context(MigrationContext.configure(sync_conn)):
            migration.upgrade()

    await (await dbsession.connection()).run_sync(run)
    after = await holders()
    assert "operator" not in after and "viewer" not in after
    assert {"admin", "auditor", own.name} <= after


# -- what it names -----------------------------------------------------------------------------------------


async def test_an_agent_or_a_team_shows_only_when_k_people_hold_it(
    gateway: AsyncSession,  # noqa: F811
) -> None:
    db = gateway
    five = [await _person(db) for _ in range(3)]
    grant_team = await _team(db, await _person(db), await _person(db), await _person(db, active=False))
    wide = await _agent(db, *five, team=grant_team)  # 3 + 2 active people (one more, inactive)
    narrow = await _agent(db, *five[:2], await _person(db, active=False), team=await _team(db, five[2]))
    big_team = await _team(db)
    for _ in range(5):
        await _person(db, team=big_team)
    small_team = await _team(db)
    for _ in range(4):
        await _person(db, team=small_team)
    await _person(db, team=small_team, active=False)

    wide_call = await _call(db, agent_id=str(wide.id), group_id=str(big_team.id), turn_id="t1", age_sec=40)
    narrow_call = await _call(db, agent_id=str(narrow.id), group_id=str(small_team.id), turn_id="t2", age_sec=30)
    odd = await _call(db, agent_id="not-a-uuid", group_id="not-a-uuid", age_sec=20)
    plain = await _call(db, age_sec=10)

    svc = LLMCallsService(_factory(db), shown=calls_people.shown_for(db))
    calls = {c["request_id"]: c for c in (await svc.list_calls(_window()))["items"]}
    assert (calls[wide_call]["agent_id"], calls[wide_call]["agent_hidden"]) == (str(wide.id), False)
    assert (calls[wide_call]["group_id"], calls[wide_call]["group_hidden"]) == (str(big_team.id), False)
    assert (calls[narrow_call]["agent_id"], calls[narrow_call]["agent_hidden"]) == (None, True)
    assert (calls[narrow_call]["group_id"], calls[narrow_call]["group_hidden"]) == (None, True)
    assert (calls[odd]["agent_hidden"], calls[odd]["group_hidden"]) == (True, True)
    assert calls[odd]["agent_id"] is None and calls[odd]["group_id"] is None
    assert (calls[plain]["agent_hidden"], calls[plain]["group_hidden"]) == (False, False)

    turns = {t["turn_id"]: t for t in (await svc.list_turns(_window()))["items"]}
    assert (turns["t1"]["agent_id"], turns["t1"]["agent_hidden"]) == (str(wide.id), False)
    assert (turns["t2"]["agent_id"], turns["t2"]["agent_hidden"]) == (None, True)

    detail = await svc.detail(ROW_IDS[narrow_call])
    assert detail is not None
    assert (detail["call"]["agent_id"], detail["call"]["group_id"]) == (None, None)
    assert all(c["agent_id"] is None and c["agent_hidden"] for c in detail["turn_calls"])

    # A higher k applies the same everywhere: five people are too few for six.
    db.add(SystemSettingValue(key="usage.min_group_size", value_json={"value": 6}))
    await db.flush()
    again = {c["request_id"]: c for c in (await svc.list_calls(_window()))["items"]}
    assert (again[wide_call]["agent_hidden"], again[wide_call]["group_hidden"]) == (True, True)


async def test_without_a_lookup_no_agent_or_team_is_named(gateway: AsyncSession) -> None:  # noqa: F811
    rid = await _call(gateway, agent_id=str(uuid.uuid4()), group_id=str(uuid.uuid4()))
    svc = LLMCallsService(_factory(gateway))
    (call,) = [c for c in (await svc.list_calls(_window()))["items"] if c["request_id"] == rid]
    assert (call["agent_id"], call["group_id"], call["agent_hidden"], call["group_hidden"]) == (None, None, True, True)


async def test_the_route_asks_the_backend_database(dbsession: AsyncSession) -> None:
    providers, runtimes = MagicMock(), MagicMock()

    async def none() -> list[Any]:
        return []

    providers.list_all, runtimes.list_all = none, none
    request = MagicMock()
    request.app.state = MagicMock(spec=[])
    svc = await get_llm_calls_service(request, providers, runtimes, dbsession)
    assert svc._shown is not None  # noqa: SLF001
