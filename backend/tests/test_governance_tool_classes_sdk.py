"""Tool classes with their origin, and the SDK tools an admin accepts per agent (0.7.5).

``llm_gateway_tool_classification`` and ``agent_client_manifest`` live in the gateway's database; here they
are made in the test database, on the test's connection, and go with its rollback. Admin-only on every
request (ASVS 5.0 V8.2.1); every change and accept is in the audit trail with the row before and after.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette import status

from faden_backend.db.models.containers import AuditEvent, AuditResult
from faden_backend.db.models.users import User, current_active_user
from faden_backend.services.agents import sdk_tools
from tests.test_governance_tool_rules import LOST_ANSWERS, failing_commits

#: The gateway's tables, as its migrations leave them (t00lc1a55 + t00ld3f5; the manifest's columns used here).
_CLASS_TABLE = """
CREATE TABLE llm_gateway_tool_classification (
    id uuid PRIMARY KEY, tenant_id varchar(128) NOT NULL, tool_pattern varchar(256) NOT NULL,
    tool_class varchar(16) NOT NULL, open_world boolean, note text, priority integer NOT NULL,
    origin varchar(16) NOT NULL DEFAULT 'admin', agent_id varchar(128), declared_by varchar(64),
    created_by varchar(128), updated_by varchar(128),
    created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT ck_tool_class_origin CHECK (origin IN ('admin', 'default', 'sdk')),
    CONSTRAINT ck_tool_class_sdk_agent CHECK ((origin = 'sdk') = (agent_id IS NOT NULL))
)"""
_CLASS_INDEX = (
    "CREATE UNIQUE INDEX uq_tool_class_default ON llm_gateway_tool_classification (tenant_id, tool_pattern) "
    "WHERE origin = 'default'"
)
_SEED_TABLE = """
CREATE TABLE llm_gateway_tool_defaults_seed (
    tenant_id varchar(128) PRIMARY KEY, version integer NOT NULL, seeded_at timestamptz NOT NULL DEFAULT now()
)"""
_MANIFEST_TABLE = """
CREATE TABLE agent_client_manifest (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(), tenant_id varchar(128) NOT NULL, agent_id varchar(128) NOT NULL,
    sha256 varchar(64) NOT NULL, source varchar(16) NOT NULL, app_name varchar(100) NOT NULL,
    app_version varchar(50) NOT NULL, manifest json NOT NULL, first_seen_at timestamptz NOT NULL,
    last_seen_at timestamptz NOT NULL, reports integer NOT NULL, last_user_id varchar(128)
)"""

AGENT = "agent-1"
UPDATE_PLAN = {"name": "update_plan", "class": "read", "open_world": False, "schema_sha256": "a" * 64}
ROUTES = (
    ("GET", "/api/admin/governance/tool-classes", None),
    ("POST", "/api/admin/governance/tool-classes/defaults", None),
    ("POST", "/api/admin/governance/tool-classes", {"tool_pattern": "read_page", "tool_class": "read"}),
    ("PUT", f"/api/admin/governance/tool-classes/{uuid.uuid4()}", {"tool_pattern": "x", "tool_class": "read"}),
    ("DELETE", f"/api/admin/governance/tool-classes/{uuid.uuid4()}", None),
    ("GET", "/api/admin/governance/sdk-tools", None),
    ("POST", "/api/admin/governance/sdk-tools/accept",
     {"agent_id": AGENT, "name": "update_plan", "tool_class": "read"}),
)


@pytest.fixture
async def gateway_db(fastapi_app: FastAPI, dbsession: AsyncSession) -> AsyncIterator[AsyncSession]:
    for ddl in (_CLASS_TABLE, _CLASS_INDEX, _SEED_TABLE, _MANIFEST_TABLE):
        await dbsession.execute(text(ddl))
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


async def _default_row(db: AsyncSession, name: str = "find_tool") -> str:
    row_id = uuid.uuid4()
    await db.execute(text(
        "INSERT INTO llm_gateway_tool_classification (id, tenant_id, tool_pattern, tool_class, open_world, "
        "priority, origin) VALUES (:id, 'default', :name, 'read', false, 1000, 'default')",
    ), {"id": row_id, "name": name})
    return str(row_id)


async def _declare(db: AsyncSession, *tools: dict, agent: str = AGENT) -> None:
    now = datetime.now(UTC)
    manifest = {"app": {"name": "EPLAN add-in", "version": "2.1.0"},
                "sdk": {"language": "dotnet", "version": "0.3.8"}, "sdk_tools": list(tools)}
    await db.execute(text(
        "INSERT INTO agent_client_manifest (tenant_id, agent_id, sha256, source, app_name, app_version, manifest, "
        "first_seen_at, last_seen_at, reports) VALUES ('default', :agent, :sha, 'app', 'EPLAN add-in', '2.1.0', "
        "CAST(:manifest AS json), :now, :now, 1)",
    ), {"agent": agent, "sha": uuid.uuid4().hex * 2, "manifest": json.dumps(manifest), "now": now})


async def _audit(db: AsyncSession, target_id: str) -> list[tuple[str, dict]]:
    rows = await db.execute(
        select(AuditEvent.action, AuditEvent.metadata_json).where(AuditEvent.target_id == target_id)
        .order_by(AuditEvent.seq),
    )
    return [(action, json.loads(meta)) for action, meta in rows]


async def _seed(client: AsyncClient) -> bool:
    """What the console does as it opens the tool classes: give the tenant core's defaults, once."""
    r = await client.post("/api/admin/governance/tool-classes/defaults")
    assert r.status_code == status.HTTP_200_OK, r.text
    return bool(r.json()["seeded"])


@pytest.mark.parametrize(("method", "path", "body"), ROUTES, ids=[f"{m} {p.split('/')[-1]}" for m, p, _ in ROUTES])
async def test_every_route_is_for_admins_only(  # noqa: PLR0917 - fixtures and parameters
    client: AsyncClient, gateway_db: AsyncSession, member: User, method: str, path: str, body: dict | None,
) -> None:
    """F2: a signed-in user without the permission gets 403, every time."""
    r = await client.request(method, path, json=body)
    assert r.status_code == status.HTTP_403_FORBIDDEN, r.text


@pytest.mark.parametrize("lost", LOST_ANSWERS)
async def test_class_and_seed_changes_that_hold_though_the_commit_answer_was_lost_stand(
    lost: Exception, client: AsyncClient, fastapi_app: FastAPI, gateway_db: AsyncSession, admin: User,
) -> None:
    """F11: each route reads its change back after a lost commit answer; a change that holds keeps its entry alone."""
    failing_commits(fastapi_app, error=lost)
    assert await _seed(client) is True
    made = await client.post("/api/admin/governance/tool-classes",
                             json={"tool_pattern": "mcp.github.*", "tool_class": "write"})
    assert made.status_code == status.HTTP_201_CREATED, made.text
    rule = made.json()
    changed = await client.put(f"/api/admin/governance/tool-classes/{rule['id']}",
                               json={"tool_pattern": "mcp.github.*", "tool_class": "destructive"})
    assert changed.status_code == status.HTTP_200_OK, changed.text
    gone = await client.delete(f"/api/admin/governance/tool-classes/{rule['id']}")
    assert gone.status_code == status.HTTP_204_NO_CONTENT, gone.text
    second = (await gateway_db.execute(
        select(AuditEvent.action).where(
            AuditEvent.action.endswith(".failed") | AuditEvent.action.endswith(".unconfirmed"),
        ),
    )).scalars().all()
    assert second == []


async def test_a_class_rule_change_is_audited_with_old_and_new(
    client: AsyncClient, gateway_db: AsyncSession, admin: User,
) -> None:
    """F11: create, change and delete each leave an entry: who, the tenant, the row before and after."""
    made = await client.post("/api/admin/governance/tool-classes",
                             json={"tool_pattern": "mcp.github.*", "tool_class": "write"})
    assert made.status_code == status.HTTP_201_CREATED, made.text
    rule = made.json()
    assert (rule["origin"], rule["created_by"]) == ("admin", str(admin.id))
    changed = await client.put(f"/api/admin/governance/tool-classes/{rule['id']}",
                               json={"tool_pattern": "mcp.github.*", "tool_class": "destructive"})
    assert changed.status_code == status.HTTP_200_OK, changed.text
    gone = await client.delete(f"/api/admin/governance/tool-classes/{rule['id']}")
    assert gone.status_code == status.HTTP_204_NO_CONTENT, gone.text

    entries = await _audit(gateway_db, rule["id"])
    assert [a for a, _ in entries] == [
        "governance.tool_class.create", "governance.tool_class.update", "governance.tool_class.delete",
    ]
    assert entries[0][1]["old"] is None and entries[0][1]["new"]["tool_class"] == "write"
    assert (entries[1][1]["old"]["tool_class"], entries[1][1]["new"]["tool_class"]) == ("write", "destructive")
    assert entries[2][1]["new"] is None and entries[2][1]["tenant_id"] == "default"


async def test_opening_tool_classes_seeds_the_defaults_once(
    client: AsyncClient, gateway_db: AsyncSession, admin: User,
) -> None:
    """A tenant not given core's defaults gets them, audited; a deleted one does not come back.

    Reading writes nothing (ASVS 5.0 V3.5.3): the console's POST seeds, and the request check covers it.
    """
    assert (await client.get("/api/admin/governance/tool-classes")).json()["data"] == []
    assert await _audit(gateway_db, "default") == []
    assert await _seed(client) is True
    listed = (await client.get("/api/admin/governance/tool-classes")).json()["data"]
    assert sorted((r["tool_pattern"], r["tool_class"], r["open_world"], r["origin"]) for r in listed) == [
        ("find_tool", "read", False, "default"), ("load_skill", "read", False, "default"),
        ("read_result", "read", False, "default"), ("read_skill_resource", "read", False, "default"),
        ("web_search", "read", True, "default"),
    ]
    assert [a for a, _ in await _audit(gateway_db, "default")] == ["governance.tool_defaults.seed"]
    find_tool = next(r for r in listed if r["tool_pattern"] == "find_tool")
    await client.delete(f"/api/admin/governance/tool-classes/{find_tool['id']}")
    assert await _seed(client) is False
    again = (await client.get("/api/admin/governance/tool-classes")).json()["data"]
    assert "find_tool" not in {r["tool_pattern"] for r in again}
    assert [a for a, _ in await _audit(gateway_db, "default")] == ["governance.tool_defaults.seed"]


async def test_a_changed_default_becomes_the_admins_rule(
    client: AsyncClient, gateway_db: AsyncSession, admin: User,
) -> None:
    row_id = await _default_row(gateway_db)
    await gateway_db.execute(text(
        "INSERT INTO llm_gateway_tool_defaults_seed (tenant_id, version) VALUES ('default', 1)",
    ))
    listed = (await client.get("/api/admin/governance/tool-classes")).json()["data"]
    assert [(r["tool_pattern"], r["origin"]) for r in listed] == [("find_tool", "default")]

    noted = await client.put(f"/api/admin/governance/tool-classes/{row_id}", json={
        "tool_pattern": "find_tool", "tool_class": "read", "open_world": False, "priority": 900, "note": "Ours.",
    })
    assert noted.status_code == status.HTTP_200_OK, noted.text
    assert noted.json()["origin"] == "default", "a note or priority alone keeps it core's, after the contract"
    r = await client.put(f"/api/admin/governance/tool-classes/{row_id}",
                         json={"tool_pattern": "find_tool", "tool_class": "write", "priority": 1000})
    assert r.status_code == status.HTTP_200_OK, r.text
    assert (r.json()["origin"], r.json()["tool_class"]) == ("admin", "write")


@pytest.mark.parametrize("pattern", ["read_[ab]", "a**b", "x" * 129, "read page", "*a*b*c*d*e"])
async def test_a_bad_pattern_is_refused(
    client: AsyncClient, gateway_db: AsyncSession, admin: User, pattern: str,
) -> None:
    """F10: checked at the boundary, before anything is kept."""
    r = await client.post("/api/admin/governance/tool-classes", json={"tool_pattern": pattern, "tool_class": "read"})
    assert r.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT, r.text


@pytest.mark.parametrize("name", ["delegate", "update_plan", "web_search"])
async def test_no_sdk_tool_can_be_accepted_in_this_version(
    client: AsyncClient, gateway_db: AsyncSession, admin: User, name: str,
) -> None:
    """F13: another tool may carry the name; the refusal names the rule and is audited; the proposal stays."""
    await _seed(client)
    listed = (await client.get("/api/admin/governance/tool-classes")).json()["data"]
    web_search = next(r for r in listed if r["tool_pattern"] == "web_search")
    await client.delete(f"/api/admin/governance/tool-classes/{web_search['id']}")  # so web_search is proposed
    await _declare(gateway_db, {"name": name, "class": "read", "open_world": False})
    [proposal] = (await client.get("/api/admin/governance/sdk-tools")).json()["data"]
    assert (proposal["name"], proposal["status"], proposal["acceptable"]) == (name, "proposed", False)

    r = await client.post(
        "/api/admin/governance/sdk-tools/accept",
        json={"agent_id": AGENT, "name": name, "tool_class": "read", "open_world": False},
    )
    assert r.status_code == status.HTTP_409_CONFLICT, r.text
    assert r.json()["detail"] == sdk_tools.ACCEPT_REFUSED
    assert "may carry the same name" in r.json()["detail"]
    rows = await gateway_db.execute(text("SELECT count(*) FROM llm_gateway_tool_classification WHERE origin = 'sdk'"))
    assert rows.scalar_one() == 0
    refused = (await gateway_db.execute(
        select(AuditEvent.action, AuditEvent.result).where(AuditEvent.target_id == f"{AGENT}:{name}"),
    )).all()
    assert [tuple(e) for e in refused] == [("governance.sdk_tool.accept", AuditResult.DENY)]


async def test_an_sdk_tool_is_accepted_only_when_declared_and_then_for_its_agent(
    client: AsyncClient, gateway_db: AsyncSession, admin: User, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """F1, F9, the mechanism kept for later: nothing to accept without a declaration; then bound to agent and name."""
    monkeypatch.setattr(sdk_tools, "ACCEPTING", True)
    body = {"agent_id": AGENT, "name": "update_plan", "tool_class": "read", "open_world": False}
    r = await client.post("/api/admin/governance/sdk-tools/accept", json=body)
    assert r.status_code == status.HTTP_409_CONFLICT, r.text

    await _declare(gateway_db, UPDATE_PLAN)
    proposals = (await client.get("/api/admin/governance/sdk-tools")).json()["data"]
    assert [(p["agent_id"], p["name"], p["status"]) for p in proposals] == [(AGENT, "update_plan", "proposed")]

    r = await client.post("/api/admin/governance/sdk-tools/accept", json=body)
    assert r.status_code == status.HTTP_200_OK, r.text
    accepted = r.json()
    assert (accepted["origin"], accepted["agent_id"], accepted["tool_pattern"]) == ("sdk", AGENT, "update_plan")
    assert accepted["declared_by"] == "dotnet 0.3.8"

    again = await client.post("/api/admin/governance/sdk-tools/accept", json={**body, "tool_class": "write"})
    assert again.json()["id"] == accepted["id"] and again.json()["tool_class"] == "write"
    entries = await _audit(gateway_db, accepted["id"])
    assert [a for a, _ in entries] == ["governance.sdk_tool.accept", "governance.sdk_tool.accept"]
    assert entries[1][1]["old"]["tool_class"] == "read" and entries[1][1]["new"]["tool_class"] == "write"

    other = await client.post("/api/admin/governance/sdk-tools/accept", json={**body, "agent_id": "agent-2"})
    assert other.status_code == status.HTTP_409_CONFLICT, "not declared by that agent's apps"
    star = await client.post("/api/admin/governance/sdk-tools/accept", json={**body, "name": "update_*"})
    assert star.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT


async def test_a_declared_default_is_a_proposal_only_once_deleted(
    client: AsyncClient, gateway_db: AsyncSession, admin: User,
) -> None:
    """The SDKs declare all their own tools: a default's name proposes nothing while the defaults cover it."""
    await _declare(gateway_db, {"name": "web_search", "class": "read", "open_world": True}, UPDATE_PLAN)
    proposals = (await client.get("/api/admin/governance/sdk-tools")).json()["data"]
    assert [p["name"] for p in proposals] == ["update_plan"], "not seeded: core's code covers web_search"

    await _seed(client)
    listed = (await client.get("/api/admin/governance/tool-classes")).json()["data"]
    web_search = next(r for r in listed if r["tool_pattern"] == "web_search")
    r = await client.put(f"/api/admin/governance/tool-classes/{web_search['id']}",
                         json={"tool_pattern": "web_search", "tool_class": "write", "open_world": True})
    assert r.status_code == status.HTTP_200_OK and r.json()["origin"] == "admin"
    proposals = (await client.get("/api/admin/governance/sdk-tools")).json()["data"]
    assert [p["name"] for p in proposals] == ["update_plan"], "an edited default still covers its name"

    await client.delete(f"/api/admin/governance/tool-classes/{web_search['id']}")
    proposals = (await client.get("/api/admin/governance/sdk-tools")).json()["data"]
    assert [(p["name"], p["status"]) for p in proposals] == [("update_plan", "proposed"), ("web_search", "proposed")]


async def test_an_accepted_sdk_tool_keeps_its_name(
    client: AsyncClient, gateway_db: AsyncSession, admin: User, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sdk_tools, "ACCEPTING", True)
    await _declare(gateway_db, UPDATE_PLAN)
    accepted = (await client.post("/api/admin/governance/sdk-tools/accept",
                                  json={"agent_id": AGENT, "name": "update_plan", "tool_class": "read"})).json()
    r = await client.put(f"/api/admin/governance/tool-classes/{accepted['id']}",
                         json={"tool_pattern": "update_*", "tool_class": "read"})
    assert r.status_code == status.HTTP_409_CONFLICT, r.text
    r = await client.put(f"/api/admin/governance/tool-classes/{accepted['id']}",
                         json={"tool_pattern": "update_plan", "tool_class": "destructive"})
    assert r.status_code == status.HTTP_200_OK, r.text
    assert (r.json()["origin"], r.json()["agent_id"]) == ("sdk", AGENT)
