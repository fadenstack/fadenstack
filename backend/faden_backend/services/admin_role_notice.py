"""Told to administrators while accounts hold the ``admin`` role without the administrator right.

The built-in ``admin`` role holds every permission but one. An account that has it and is not a superuser
keeps most of what an administrator can do through the API, so the notice (``admin_role_without_right``,
a warning) lists those accounts until an administrator has looked at each one.

An account holds the role directly (``user_roles``) or through a team (``user_groups`` and
``group_roles``), as ``RbacDAO.get_user_permissions`` counts it. It is a query, with nothing stored of its
own. A superuser marks accounts as reviewed (``POST /api/admin/notices/admin-role-without-right/reviewed``);
each review is one ``user.admin_role.reviewed`` audit event for the account. A review counts only when it is
not older than the account's newest hold of the role (``created_at`` of those rows): a role given again, or
a team that gives it, is told again.
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import String, Subquery, cast, func, literal, or_, select, union_all
from sqlalchemy.ext.asyncio import AsyncSession

from faden_backend.db.models.containers import AuditEvent, AuditResult
from faden_backend.db.models.groups import GroupRole, UserGroup
from faden_backend.db.models.rbac import Role, UserRole
from faden_backend.db.models.users import User
from faden_backend.services.extensions import AdminNotice

ROLE = "admin"
CODE = "admin_role_without_right"
#: The audit event written for each account marked as reviewed.
REVIEWED_ACTION = "user.admin_role.reviewed"
SEPARATOR = ", "


def _holds() -> Subquery:
    """Each hold of the ``admin`` role: (user_id, since, through a team)."""
    direct = (
        select(
            UserRole.user_id.label("user_id"), UserRole.created_at.label("since"), literal(False).label("team"),
        )
        .join(Role, Role.id == UserRole.role_id)
        .where(Role.name == ROLE)
    )
    team = (
        select(
            UserGroup.user_id.label("user_id"),
            func.greatest(UserGroup.created_at, GroupRole.created_at).label("since"),
            literal(True).label("team"),
        )
        .join(GroupRole, GroupRole.group_id == UserGroup.group_id)
        .join(Role, Role.id == GroupRole.role_id)
        .where(Role.name == ROLE)
    )
    return union_all(direct, team).subquery()


async def unreviewed(session: AsyncSession) -> list[User]:
    """Accounts holding the ``admin`` role, not superusers, unreviewed since their newest hold, by address."""
    holds = _holds()
    newest = (
        select(holds.c.user_id, func.max(holds.c.since).label("since"))
        .group_by(holds.c.user_id)
        .subquery()
    )
    reviewed = (
        select(AuditEvent.target_id, func.max(AuditEvent.time).label("at"))
        .where(
            AuditEvent.action == REVIEWED_ACTION,
            AuditEvent.target_type == "user",
            AuditEvent.result == AuditResult.ALLOW,
        )
        .group_by(AuditEvent.target_id)
        .subquery()
    )
    rows = await session.scalars(
        select(User)
        .join(newest, newest.c.user_id == User.id)
        .outerjoin(reviewed, reviewed.c.target_id == cast(User.id, String))
        .where(User.is_superuser.is_(False), or_(reviewed.c.at.is_(None), reviewed.c.at < newest.c.since))
        .order_by(User.email),
    )
    return list(rows)


async def held_through_team(session: AsyncSession, user_id: uuid.UUID) -> bool:
    """Whether *user_id* holds the ``admin`` role through a team."""
    holds = _holds()
    found = await session.scalar(
        select(holds.c.user_id).where(holds.c.user_id == user_id, holds.c.team.is_(True)).limit(1),
    )
    return found is not None


async def notices(session: Any) -> list[AdminNotice]:
    """``admin_role_without_right`` (a warning) with the accounts' addresses, sorted, joined by ``, ``."""
    users = await unreviewed(session)
    if not users:
        return []
    names = SEPARATOR.join(sorted(user.email for user in users))
    return [AdminNotice(code=CODE, severity="warning", params={"names": names})]
