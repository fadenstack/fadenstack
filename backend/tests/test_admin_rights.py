"""The administrator right and the auditor role: granted, removed and handed over, recorded with the reason."""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette import status

from faden_backend.db.dao.rbac_dao import RbacDAO
from faden_backend.db.models.containers import AuditEvent
from faden_backend.db.models.groups import Group, GroupRole, UserGroup
from faden_backend.db.models.users import User, current_active_user
from faden_backend.services import admin_role_notice
from faden_backend.web.api.admin.dependencies import get_root_mode_active
from faden_backend.web.api.llm.dependencies import get_llm_service

REASON = "Pat moves to another team"


async def _person(db: AsyncSession, email: str, *, admin: bool = False) -> User:
    user = User(
        id=uuid.uuid4(), email=email, hashed_password="x", is_active=True, is_verified=True, is_superuser=admin,
    )
    db.add(user)
    await db.flush()
    return user


@pytest.fixture
async def people(fastapi_app: FastAPI, dbsession: AsyncSession) -> tuple[User, User]:
    admin = await _person(dbsession, f"pat-{uuid.uuid4().hex[:6]}@example.com", admin=True)
    other = await _person(dbsession, f"sam-{uuid.uuid4().hex[:6]}@example.com")
    fastapi_app.dependency_overrides[current_active_user] = lambda: admin
    fastapi_app.dependency_overrides[get_root_mode_active] = lambda: True
    return admin, other


async def _event(db: AsyncSession, action: str) -> AuditEvent:
    return (await db.execute(select(AuditEvent).where(AuditEvent.action == action))).scalar_one()


@pytest.mark.anyio
async def test_granting_needs_root_mode_and_a_reason(
    client: AsyncClient, fastapi_app: FastAPI, people: tuple[User, User],
) -> None:
    _, other = people
    short = await client.put(f"/api/admin/users/{other.id}/administrator", json={"administrator": True, "reason": "x"})
    assert short.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    fastapi_app.dependency_overrides[get_root_mode_active] = lambda: False
    no_root = await client.put(
        f"/api/admin/users/{other.id}/administrator", json={"administrator": True, "reason": REASON},
    )
    assert no_root.status_code == status.HTTP_403_FORBIDDEN
    assert "Root Mode" in no_root.json()["detail"]


@pytest.mark.anyio
async def test_granting_and_removing_are_recorded_with_the_reason(
    client: AsyncClient, dbsession: AsyncSession, people: tuple[User, User],
) -> None:
    _, other = people
    r = await client.put(f"/api/admin/users/{other.id}/administrator", json={"administrator": True, "reason": REASON})
    assert r.status_code == status.HTTP_200_OK, r.text
    assert r.json()["is_superuser"] is True
    grant = await _event(dbsession, "user.administrator.grant")
    assert json.loads(grant.metadata_json or "{}") == {"email": other.email, "reason": REASON}
    assert grant.severity == "high"

    r = await client.put(f"/api/admin/users/{other.id}/administrator", json={"administrator": False, "reason": REASON})
    assert r.status_code == status.HTTP_200_OK, r.text
    assert (await _event(dbsession, "user.administrator.remove")).target_id == str(other.id)


@pytest.mark.anyio
async def test_the_last_administrator_keeps_the_right(
    client: AsyncClient, dbsession: AsyncSession, people: tuple[User, User],
) -> None:
    admin, _ = people
    others = (await dbsession.execute(
        select(User).where(User.is_superuser.is_(True), User.id != admin.id),
    )).scalars().all()
    for user in others:  # this test's install has one administrator
        user.is_superuser = False
    await dbsession.flush()
    r = await client.put(f"/api/admin/users/{admin.id}/administrator", json={"administrator": False, "reason": REASON})
    assert r.status_code == status.HTTP_409_CONFLICT


@pytest.mark.anyio
async def test_the_administrator_right_is_handed_over_in_one_step(
    client: AsyncClient, dbsession: AsyncSession, people: tuple[User, User],
) -> None:
    admin, other = people
    r = await client.post(
        f"/api/admin/users/{admin.id}/hand-over",
        json={"right": "administrator", "to_user_id": str(other.id), "reason": REASON},
    )
    assert r.status_code == status.HTTP_200_OK, r.text
    await dbsession.refresh(admin)
    await dbsession.refresh(other)
    assert (admin.is_superuser, other.is_superuser) == (False, True)
    event = await _event(dbsession, "user.right.hand_over")
    assert json.loads(event.metadata_json or "{}") == {
        "right": "administrator", "from": admin.email, "to": other.email, "reason": REASON, "admin_role": "none",
    }


@pytest.mark.anyio
async def test_the_auditor_role_is_handed_over(
    client: AsyncClient, dbsession: AsyncSession, people: tuple[User, User],
) -> None:
    _, other = people
    rbac = RbacDAO(dbsession)
    await rbac.seed_defaults()
    auditor = await rbac.get_role_by_name("auditor")
    assert auditor is not None
    holder = await _person(dbsession, f"kim-{uuid.uuid4().hex[:6]}@example.com")
    await rbac.assign_role(holder.id, auditor.id)
    await dbsession.flush()

    r = await client.post(
        f"/api/admin/users/{holder.id}/hand-over",
        json={"right": "auditor", "to_user_id": str(other.id), "reason": REASON},
    )
    assert r.status_code == status.HTTP_200_OK, r.text
    assert "auditor" in {role.name for role in await rbac.get_user_roles(other.id)}
    assert "auditor" not in {role.name for role in await rbac.get_user_roles(holder.id)}


@pytest.mark.anyio
async def test_the_auditor_reads_the_audit_and_viewers_do_not(dbsession: AsyncSession) -> None:
    rbac = RbacDAO(dbsession)
    await rbac.seed_defaults()
    for name, expected in (("auditor", True), ("admin", True), ("viewer", False), ("operator", False)):
        role = await rbac.get_role_by_name(name)
        assert role is not None
        person = await _person(dbsession, f"{name}-{uuid.uuid4().hex[:6]}@example.com")
        await rbac.assign_role(person.id, role.id)
        await dbsession.flush()
        assert await rbac.has_permission(person.id, "audit", "read") is expected, name


async def _with_admin_role(db: AsyncSession, user: User) -> RbacDAO:
    rbac = RbacDAO(db)
    await rbac.seed_defaults()
    role = await rbac.get_role_by_name("admin")
    assert role is not None
    await rbac.assign_role(user.id, role.id)
    await db.flush()
    return rbac


async def _holds_admin_role(rbac: RbacDAO, user: User) -> bool:
    return "admin" in {role.name for role in await rbac.get_user_roles(user.id)}


@pytest.mark.anyio
async def test_removing_the_right_takes_the_admin_role_unless_it_is_kept(
    client: AsyncClient, dbsession: AsyncSession, people: tuple[User, User],
) -> None:
    """ASVS 5.0 V8.2.1: the person who loses the right loses the role that held its permissions, by default."""
    _, other = people
    keeper = await _person(dbsession, f"kim-{uuid.uuid4().hex[:6]}@example.com", admin=True)
    plain = await _person(dbsession, f"lee-{uuid.uuid4().hex[:6]}@example.com", admin=True)
    other.is_superuser = True
    rbac = await _with_admin_role(dbsession, other)
    await _with_admin_role(dbsession, keeper)

    r = await client.put(f"/api/admin/users/{other.id}/administrator", json={"administrator": False, "reason": REASON})
    assert r.status_code == status.HTTP_200_OK, r.text
    assert not await _holds_admin_role(rbac, other)
    taken = (await dbsession.execute(
        select(AuditEvent).where(AuditEvent.action == "user.administrator.remove", AuditEvent.target_id == str(other.id)),
    )).scalar_one()
    assert json.loads(taken.metadata_json or "{}") == {"email": other.email, "reason": REASON, "admin_role": "taken"}

    r = await client.put(
        f"/api/admin/users/{keeper.id}/administrator",
        json={"administrator": False, "reason": REASON, "keep_admin_role": True},
    )
    assert r.status_code == status.HTTP_200_OK, r.text
    assert await _holds_admin_role(rbac, keeper)
    kept = (await dbsession.execute(
        select(AuditEvent).where(AuditEvent.action == "user.administrator.remove", AuditEvent.target_id == str(keeper.id)),
    )).scalar_one()
    assert json.loads(kept.metadata_json or "{}")["admin_role"] == "kept"

    r = await client.put(f"/api/admin/users/{plain.id}/administrator", json={"administrator": False, "reason": REASON})
    assert r.status_code == status.HTTP_200_OK, r.text
    none = (await dbsession.execute(
        select(AuditEvent).where(AuditEvent.action == "user.administrator.remove", AuditEvent.target_id == str(plain.id)),
    )).scalar_one()
    assert json.loads(none.metadata_json or "{}")["admin_role"] == "none"


@pytest.mark.anyio
@pytest.mark.parametrize(("keep", "outcome"), [(False, "taken"), (True, "kept")])
async def test_handing_over_the_right_takes_the_admin_role_unless_it_is_kept(
    client: AsyncClient, dbsession: AsyncSession, people: tuple[User, User], keep: bool, outcome: str,
) -> None:
    admin, other = people
    rbac = await _with_admin_role(dbsession, admin)
    r = await client.post(
        f"/api/admin/users/{admin.id}/hand-over",
        json={"right": "administrator", "to_user_id": str(other.id), "reason": REASON, "keep_admin_role": keep},
    )
    assert r.status_code == status.HTTP_200_OK, r.text
    assert await _holds_admin_role(rbac, admin) is keep
    event = await _event(dbsession, "user.right.hand_over")
    assert json.loads(event.metadata_json or "{}")["admin_role"] == outcome


@pytest.mark.anyio
async def test_the_auditor_hand_over_leaves_the_admin_role_alone(
    client: AsyncClient, dbsession: AsyncSession, people: tuple[User, User],
) -> None:
    _, other = people
    kim = await _person(dbsession, f"kim-{uuid.uuid4().hex[:6]}@example.com")
    rbac = await _with_admin_role(dbsession, kim)
    auditor = await rbac.get_role_by_name("auditor")
    assert auditor is not None
    await rbac.assign_role(kim.id, auditor.id)
    await dbsession.flush()
    r = await client.post(
        f"/api/admin/users/{kim.id}/hand-over",
        json={"right": "auditor", "to_user_id": str(other.id), "reason": REASON},
    )
    assert r.status_code == status.HTTP_200_OK, r.text
    assert await _holds_admin_role(rbac, kim)
    assert "admin_role" not in json.loads((await _event(dbsession, "user.right.hand_over")).metadata_json or "{}")


@pytest.mark.anyio
@pytest.mark.parametrize(("keep", "status_code"), [(False, status.HTTP_403_FORBIDDEN), (True, status.HTTP_200_OK)])
async def test_a_person_who_lost_the_right_loses_the_runtimes_unless_the_role_is_kept(
    client: AsyncClient, fastapi_app: FastAPI, dbsession: AsyncSession, people: tuple[User, User],
    *, keep: bool, status_code: int,
) -> None:
    """The same person, signed in as before, reaches ``llm.runtimes`` only while the role is kept."""
    _, other = people
    other.is_superuser = True
    await _with_admin_role(dbsession, other)
    fastapi_app.dependency_overrides[get_llm_service] = lambda: SimpleNamespace(
        reconcile_all_runtimes=lambda _dao: _empty(),
    )
    r = await client.put(
        f"/api/admin/users/{other.id}/administrator",
        json={"administrator": False, "reason": REASON, "keep_admin_role": keep},
    )
    assert r.status_code == status.HTTP_200_OK, r.text
    await dbsession.refresh(other)
    fastapi_app.dependency_overrides[current_active_user] = lambda: other
    assert (await client.get("/api/llm/runtimes/")).status_code == status_code


async def _empty() -> list[object]:
    return []


async def _team_with_admin_role(db: AsyncSession, *members: User) -> Group:
    """A team that gives its members the ``admin`` role (``group_roles``)."""
    rbac = RbacDAO(db)
    await rbac.seed_defaults()
    role = await rbac.get_role_by_name("admin")
    assert role is not None
    team = Group(id=uuid.uuid4(), name=f"ops-{uuid.uuid4().hex[:6]}")
    db.add(team)
    await db.flush()
    db.add(GroupRole(group_id=team.id, role_id=role.id))
    db.add_all(UserGroup(user_id=member.id, group_id=team.id) for member in members)
    await db.flush()
    return team


@pytest.mark.anyio
async def test_a_team_that_gives_the_admin_role_is_recorded_and_stays(
    client: AsyncClient, dbsession: AsyncSession, people: tuple[User, User],
) -> None:
    """The team's role is the team's: removing the right leaves it, says so, and the notice lists the person."""
    _, other = people
    other.is_superuser = True
    rbac = await _with_admin_role(dbsession, other)
    await _team_with_admin_role(dbsession, other)
    r = await client.put(f"/api/admin/users/{other.id}/administrator", json={"administrator": False, "reason": REASON})
    assert r.status_code == status.HTTP_200_OK, r.text
    assert not await _holds_admin_role(rbac, other)
    event = await _event(dbsession, "user.administrator.remove")
    assert json.loads(event.metadata_json or "{}") == {
        "email": other.email, "reason": REASON, "admin_role": "taken", "admin_role_team": "held",
    }
    assert other.email in {user.email for user in await admin_role_notice.unreviewed(dbsession)}


@pytest.mark.anyio
@pytest.mark.parametrize("route", ["administrator", "hand-over"])
async def test_the_admin_role_without_the_right_changes_no_right(
    client: AsyncClient, fastapi_app: FastAPI, dbsession: AsyncSession, people: tuple[User, User], route: str,
) -> None:
    """ASVS 5.0 V8.2.1: the routes ask for the administrator right, which the role does not give."""
    admin, _ = people
    holder = await _person(dbsession, f"rex-{uuid.uuid4().hex[:6]}@example.com")
    await _with_admin_role(dbsession, holder)
    fastapi_app.dependency_overrides[current_active_user] = lambda: holder
    if route == "administrator":
        r = await client.put(
            f"/api/admin/users/{holder.id}/administrator", json={"administrator": True, "reason": REASON},
        )
    else:
        r = await client.post(
            f"/api/admin/users/{admin.id}/hand-over",
            json={"right": "administrator", "to_user_id": str(holder.id), "reason": REASON},
        )
    assert r.status_code == status.HTTP_403_FORBIDDEN, r.text
    assert not holder.is_superuser and admin.is_superuser
