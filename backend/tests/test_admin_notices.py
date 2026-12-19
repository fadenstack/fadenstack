"""GET /api/admin/notices: what core and the registered sources have to say, for superusers (services/extensions.py)."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession
from starlette import status

from faden_backend.db.dao.groups_dao import GroupDAO
from faden_backend.db.dao.rbac_dao import RbacDAO
from faden_backend.db.models.containers import AuditEvent
from faden_backend.db.models.groups import Group, GroupRole, UserGroup
from faden_backend.db.models.rbac import UserRole
from faden_backend.db.models.users import User, current_active_user
from faden_backend.services import admin_role_notice, tenant_restrictions
from faden_backend.services.extensions import AdminNotice, registry
from tests.test_agents import MIGRATIONS, _migration

pytestmark = pytest.mark.anyio


def _signed_in(app: FastAPI, *, superuser: bool) -> None:
    user = User(id=uuid.uuid4(), email="admin@example.com", hashed_password="x",  # noqa: S106
                is_active=True, is_verified=True, is_superuser=superuser)
    app.dependency_overrides[current_active_user] = lambda: user


async def _licence(session: Any) -> list[AdminNotice]:
    assert session is not None  # a source gets the request's session
    return [AdminNotice("licence_expiring", "warning", {"days": 12})]


async def _seats(_session: Any) -> list[AdminNotice]:
    return [AdminNotice("seats_over", "info", {"used": 12, "seats": 10}),
            AdminNotice("licence_expired", "error")]


async def _broken(_session: Any) -> list[AdminNotice]:
    msg = "the source is down"
    raise RuntimeError(msg)


async def test_core_has_none(fastapi_app: FastAPI, client: AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(registry, "admin_notices", [])
    _signed_in(fastapi_app, superuser=True)
    r = await client.get(fastapi_app.url_path_for("admin_notices"))
    assert r.status_code == status.HTTP_200_OK
    assert r.json() == []


async def test_every_source_errors_first(
    fastapi_app: FastAPI, client: AsyncClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(registry, "admin_notices", [_licence, _seats])
    _signed_in(fastapi_app, superuser=True)
    r = await client.get(fastapi_app.url_path_for("admin_notices"))
    assert r.json() == [
        {"code": "licence_expired", "severity": "error", "params": {}},
        {"code": "licence_expiring", "severity": "warning", "params": {"days": 12}},
        {"code": "seats_over", "severity": "info", "params": {"used": 12, "seats": 10}},
    ]


async def test_a_broken_source_hides_nothing_else(
    fastapi_app: FastAPI, client: AsyncClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(registry, "admin_notices", [_broken, _licence])
    _signed_in(fastapi_app, superuser=True)
    r = await client.get(fastapi_app.url_path_for("admin_notices"))
    assert r.status_code == status.HTTP_200_OK
    assert [n["code"] for n in r.json()] == ["licence_expiring"]
    assert "An admin notice source failed" in caplog.text


async def test_only_superusers_read_them(
    fastapi_app: FastAPI, client: AsyncClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(registry, "admin_notices", [_licence])
    _signed_in(fastapi_app, superuser=False)
    r = await client.get(fastapi_app.url_path_for("admin_notices"))
    assert r.status_code == status.HTTP_403_FORBIDDEN


async def test_nobody_without_signing_in(fastapi_app: FastAPI, client: AsyncClient) -> None:
    r = await client.get(fastapi_app.url_path_for("admin_notices"))
    assert r.status_code == status.HTTP_401_UNAUTHORIZED


async def test_a_restriction_on_the_tenant_nothing_enforces_is_told_and_can_be_lifted(
    fastapi_app: FastAPI, client: AsyncClient, dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An extension's mark on the tenant with the extension gone: a notice, and its action."""
    monkeypatch.setattr(registry, "admin_notices", [])
    admin = User(id=uuid.uuid4(), email=f"admin-{uuid.uuid4().hex[:8]}@example.com", hashed_password="x",  # noqa: S106
                 is_active=True, is_verified=True, is_superuser=True)
    dbsession.add(admin)
    await dbsession.flush()
    fastapi_app.dependency_overrides[current_active_user] = lambda: admin
    name = tenant_restrictions.TOOL_MODE_CEILINGS
    await tenant_restrictions.set_restricted(dbsession, name, on=True)
    await tenant_restrictions.set_restricted(dbsession, name, on=True)  # once is enough
    with pytest.raises(ValueError, match="does not know"):
        await tenant_restrictions.set_restricted(dbsession, "something_else", on=True)

    notices = fastapi_app.url_path_for("admin_notices")
    lift = fastapi_app.url_path_for("lift_tenant_restriction", name=name)
    assert (await client.get(notices)).json() == [
        {"code": "restriction_tool_mode_ceilings", "severity": "warning", "params": {"name": name}},
    ]
    monkeypatch.setattr(registry, "tenant_restrictions", {name})  # the extension is back
    assert (await client.get(notices)).json() == []
    assert (await client.delete(lift)).status_code == status.HTTP_409_CONFLICT
    monkeypatch.setattr(registry, "tenant_restrictions", set())

    other = fastapi_app.url_path_for("lift_tenant_restriction", name="other")
    assert (await client.delete(other)).status_code == status.HTTP_404_NOT_FOUND
    _signed_in(fastapi_app, superuser=False)
    assert (await client.delete(lift)).status_code == status.HTTP_403_FORBIDDEN
    fastapi_app.dependency_overrides[current_active_user] = lambda: admin
    assert (await client.delete(lift)).status_code == status.HTTP_204_NO_CONTENT
    assert await tenant_restrictions.marked(dbsession) == set()
    assert (await client.get(notices)).json() == []
    event = await dbsession.scalar(select(AuditEvent).where(AuditEvent.action == "tenant.restriction.lift"))
    assert event is not None and event.severity == "high" and event.actor_id == admin.id


async def test_grant_limits_are_a_restriction_core_keeps_closed_without_its_extension(
    dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """While unenforced, the gateway makes no grant (``services/gateway/tenant_restrictions.py`` there)."""
    monkeypatch.setattr(registry, "tenant_restrictions", set())
    await tenant_restrictions.set_restricted(dbsession, tenant_restrictions.GRANT_LIMITS, on=True)
    assert [r.name for r in await tenant_restrictions.unenforced(dbsession)] == ["grant_limits"]
    assert [n.code for n in await tenant_restrictions.notices(dbsession)] == ["restriction_grant_limits"]
    monkeypatch.setattr(registry, "tenant_restrictions", {tenant_restrictions.GRANT_LIMITS})
    assert await tenant_restrictions.unenforced(dbsession) == []


async def _holder(db: AsyncSession, tag: str, *, role: bool = True, superuser: bool = False) -> User:
    user = User(id=uuid.uuid4(), email=f"{tag}-{uuid.uuid4().hex[:6]}@example.com", hashed_password="x",  # noqa: S106
                is_active=True, is_verified=True, is_superuser=superuser)
    db.add(user)
    await db.flush()
    if role:
        rbac = RbacDAO(db)
        await rbac.seed_defaults()
        admin_role = await rbac.get_role_by_name("admin")
        assert admin_role is not None
        await rbac.assign_role(user.id, admin_role.id)
        await db.flush()
    return user


async def test_accounts_with_the_admin_role_and_no_right_are_told_until_reviewed(
    fastapi_app: FastAPI, client: AsyncClient, dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(registry, "admin_notices", [])
    boss = await _holder(dbsession, "boss", role=False, superuser=True)
    both = await _holder(dbsession, "both", superuser=True)  # holds the right: not on the notice
    plain = await _holder(dbsession, "plain", role=False)  # no admin role: not on the notice
    zed = await _holder(dbsession, "zed")
    amy = await _holder(dbsession, "amy")
    fastapi_app.dependency_overrides[current_active_user] = lambda: boss
    notices = fastapi_app.url_path_for("admin_notices")
    review = fastapi_app.url_path_for("review_admin_role_without_right")

    names = ", ".join(sorted([zed.email, amy.email]))
    assert (await client.get(notices)).json() == [
        {"code": "admin_role_without_right", "severity": "warning", "params": {"names": names}},
    ]

    # An account that is not on the notice cannot be reviewed through it.
    assert (await client.post(review, json={"names": f"{both.email}, {plain.email}"})).status_code == 404
    assert (await client.post(review, json={"names": amy.email})).status_code == status.HTTP_204_NO_CONTENT
    assert (await client.get(notices)).json() == [
        {"code": "admin_role_without_right", "severity": "warning", "params": {"names": zed.email}},
    ]
    events = (await dbsession.execute(
        select(AuditEvent).where(AuditEvent.action == "user.admin_role.reviewed"),
    )).scalars().all()
    assert [(e.target_id, e.actor_id) for e in events] == [(str(amy.id), boss.id)]

    assert (await client.post(review, json={"names": zed.email})).status_code == status.HTTP_204_NO_CONTENT
    assert (await client.get(notices)).json() == []
    assert await admin_role_notice.unreviewed(dbsession) == []


async def test_only_superusers_review_the_admin_role_notice(
    fastapi_app: FastAPI, client: AsyncClient, dbsession: AsyncSession,
) -> None:
    """ASVS 5.0 V8.2.1: the route asks for the administrator right; a person with only the role gets 403."""
    holder = await _holder(dbsession, "holder")
    fastapi_app.dependency_overrides[current_active_user] = lambda: holder
    review = fastapi_app.url_path_for("review_admin_role_without_right")
    assert (await client.post(review, json={"names": holder.email})).status_code == status.HTTP_403_FORBIDDEN
    assert (await dbsession.execute(
        select(AuditEvent).where(AuditEvent.action == "user.admin_role.reviewed"),
    )).first() is None


async def test_reviewing_needs_signing_in(fastapi_app: FastAPI, client: AsyncClient) -> None:
    review = fastapi_app.url_path_for("review_admin_role_without_right")
    assert (await client.post(review, json={"names": "a@example.com"})).status_code == status.HTTP_401_UNAUTHORIZED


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


async def test_the_admin_role_through_a_team_is_told_too(
    fastapi_app: FastAPI, client: AsyncClient, dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The role's permissions reach a team's members (RbacDAO.get_user_permissions), so the notice names them."""
    monkeypatch.setattr(registry, "admin_notices", [])
    boss = await _holder(dbsession, "boss", role=False, superuser=True)
    member = await _holder(dbsession, "member", role=False)
    await _team_with_admin_role(dbsession, member, boss)  # boss holds the right: not on the notice
    fastapi_app.dependency_overrides[current_active_user] = lambda: boss
    notices = fastapi_app.url_path_for("admin_notices")
    assert (await client.get(notices)).json() == [
        {"code": "admin_role_without_right", "severity": "warning", "params": {"names": member.email}},
    ]
    assert await admin_role_notice.held_through_team(dbsession, member.id)
    assert not await admin_role_notice.held_through_team(dbsession, (await _holder(dbsession, "solo")).id)


async def test_a_review_stands_until_the_role_is_given_again(
    fastapi_app: FastAPI, client: AsyncClient, dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A review is for the hold it saw: the role given again, or through a team, is told again."""
    monkeypatch.setattr(registry, "admin_notices", [])
    boss = await _holder(dbsession, "boss", role=False, superuser=True)
    amy = await _holder(dbsession, "amy")
    fastapi_app.dependency_overrides[current_active_user] = lambda: boss
    notices = fastapi_app.url_path_for("admin_notices")
    review = fastapi_app.url_path_for("review_admin_role_without_right")
    assert (await client.post(review, json={"names": amy.email})).status_code == status.HTTP_204_NO_CONTENT
    assert (await client.get(notices)).json() == []

    # The role given again after the review (a later request: a later time than the review's).
    later = func.now() + text("interval '1 minute'")
    await dbsession.execute(update(UserRole).where(UserRole.user_id == amy.id).values(created_at=later))
    told = {"code": "admin_role_without_right", "severity": "warning", "params": {"names": amy.email}}
    assert (await client.get(notices)).json() == [told]
    assert (await client.post(review, json={"names": amy.email})).status_code == status.HTTP_204_NO_CONTENT
    await dbsession.execute(
        update(AuditEvent).where(AuditEvent.target_id == str(amy.id)).values(time=func.now() + text("interval '2 minutes'")),
    )
    assert (await client.get(notices)).json() == []

    # A team that gives the role later is a new hold as well.
    team = await _team_with_admin_role(dbsession, amy)
    await dbsession.execute(
        update(GroupRole).where(GroupRole.group_id == team.id).values(created_at=func.now() + text("interval '3 minutes'")),
    )
    assert (await client.get(notices)).json() == [told]



async def test_editing_a_group_or_a_persons_roles_keeps_a_review(
    fastapi_app: FastAPI, client: AsyncClient, dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Saving a group's members or roles, or a person's roles, rewrites only what changed: a review stands."""
    monkeypatch.setattr(registry, "admin_notices", [])
    boss = await _holder(dbsession, "boss", role=False, superuser=True)
    amy = await _holder(dbsession, "amy")
    member = await _holder(dbsession, "member", role=False)
    team = await _team_with_admin_role(dbsession, member)
    fastapi_app.dependency_overrides[current_active_user] = lambda: boss
    notices = fastapi_app.url_path_for("admin_notices")
    review = fastapi_app.url_path_for("review_admin_role_without_right")
    names = ", ".join(sorted([amy.email, member.email]))
    assert (await client.post(review, json={"names": names})).status_code == status.HTTP_204_NO_CONTENT
    # The review is later than every grant so far (a later request).
    await dbsession.execute(
        update(AuditEvent).where(AuditEvent.action == "user.admin_role.reviewed")
        .values(time=func.now() + text("interval '1 minute'")),
    )
    assert (await client.get(notices)).json() == []

    rbac = RbacDAO(dbsession)
    groups = GroupDAO(dbsession)
    admin_role = await rbac.get_role_by_name("admin")
    viewer = await rbac.get_role_by_name("viewer")
    assert admin_role is not None and viewer is not None
    newcomer = await _holder(dbsession, "newcomer", role=False)
    await groups.set_group_members(team.id, [member.id, newcomer.id])
    await groups.update_group(team.id, None, None, [admin_role.id, viewer.id])
    await rbac.set_user_roles(amy.id, [admin_role.id, viewer.id])
    await dbsession.flush()

    # Only the newcomer is new on the notice; amy and member keep their review.
    assert (await client.get(notices)).json() == [
        {"code": "admin_role_without_right", "severity": "warning", "params": {"names": newcomer.email}},
    ]
    await groups.set_group_members(team.id, [member.id])
    await rbac.set_user_roles(amy.id, [viewer.id])
    await dbsession.flush()
    assert (await client.get(notices)).json() == []
    assert {r.name for r in await rbac.get_user_roles(amy.id)} == {"viewer"}


async def test_the_grant_time_migration_upgrades_and_downgrades(dbsession: AsyncSession) -> None:
    """Down and up on the test database (made from the models), inside the test's transaction."""
    import sqlalchemy as sa
    from alembic.autogenerate import compare_metadata
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    from faden_backend.db.meta import meta

    migration = _migration(MIGRATIONS / "2026-12-18-12-00_gr4nt3d.py", "gr4nt3d")
    assert (migration.revision, migration.down_revision) == ("gr4nt3d", "0ffsw1t")
    tables = ("user_roles", "group_roles", "user_groups")

    def stamped(sync_conn: Any) -> set[str]:
        inspector = sa.inspect(sync_conn)
        return {t for t in tables if "created_at" in {c["name"] for c in inspector.get_columns(t)}}

    def run(sync_conn: Any) -> None:
        context = MigrationContext.configure(sync_conn)
        with Operations.context(context):
            migration.downgrade()
            assert stamped(sync_conn) == set()
            migration.upgrade()
            assert stamped(sync_conn) == set(tables)
            diffs = [d for d in compare_metadata(context, meta) if any(t in repr(d) for t in tables)]
            assert diffs == []

    await (await dbsession.connection()).run_sync(run)
