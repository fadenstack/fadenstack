"""The users list names each person's teams: the memberships that give them the teams' roles.

The home team (``usage_group_id``) is separate: it says where usage is counted and gives no rights,
so it is not in ``teams`` unless the person is also a member.
"""

from __future__ import annotations

import uuid

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession
from starlette import status

from faden_backend.db.models.groups import Group, UserGroup
from faden_backend.db.models.users import User, current_active_user


async def _seed_user(dbsession: AsyncSession, *, email: str, is_superuser: bool) -> User:
    user = User(
        id=uuid.uuid4(),
        email=email,
        hashed_password="not-a-real-hash",  # noqa: S106
        is_active=True,
        is_verified=True,
        is_superuser=is_superuser,
    )
    dbsession.add(user)
    await dbsession.flush()
    return user


async def _seed_group(dbsession: AsyncSession, name: str) -> Group:
    group = Group(name=f"{name}-{uuid.uuid4().hex[:8]}", description=None)
    dbsession.add(group)
    await dbsession.flush()
    return group


@pytest.fixture
async def superuser(dbsession: AsyncSession) -> User:
    return await _seed_user(dbsession, email="admin-teams@example.com", is_superuser=True)


async def test_the_list_names_memberships_not_the_home_team(
    fastapi_app: FastAPI,
    client: AsyncClient,
    dbsession: AsyncSession,
    superuser: User,
) -> None:
    fastapi_app.dependency_overrides[current_active_user] = lambda: superuser
    person = await _seed_user(dbsession, email="member-teams@example.com", is_superuser=False)
    lab = await _seed_group(dbsession, "lab")
    sales = await _seed_group(dbsession, "sales")
    finance = await _seed_group(dbsession, "finance")
    dbsession.add(UserGroup(user_id=person.id, group_id=lab.id))
    dbsession.add(UserGroup(user_id=person.id, group_id=sales.id, source="provider:entra"))
    person.usage_group_id = finance.id
    await dbsession.flush()

    resp = await client.get(fastapi_app.url_path_for("list_users_with_roles"))

    assert resp.status_code == status.HTTP_200_OK, resp.text
    row = next(u for u in resp.json() if u["id"] == str(person.id))
    assert row["teams"] == [
        {"id": str(lab.id), "name": lab.name, "source": None, "archived": False},
        {"id": str(sales.id), "name": sales.name, "source": "provider:entra", "archived": False},
    ]
    assert row["usage_group_name"] == finance.name


async def test_someone_in_no_team_has_an_empty_list(
    fastapi_app: FastAPI,
    client: AsyncClient,
    dbsession: AsyncSession,
    superuser: User,
) -> None:
    fastapi_app.dependency_overrides[current_active_user] = lambda: superuser
    person = await _seed_user(dbsession, email="loner-teams@example.com", is_superuser=False)

    resp = await client.get(fastapi_app.url_path_for("list_users_with_roles"))

    row = next(u for u in resp.json() if u["id"] == str(person.id))
    assert row["teams"] == []


async def test_a_user_without_admin_rights_gets_403(
    fastapi_app: FastAPI,
    client: AsyncClient,
    dbsession: AsyncSession,
) -> None:
    plain = await _seed_user(dbsession, email="plain-teams@example.com", is_superuser=False)
    fastapi_app.dependency_overrides[current_active_user] = lambda: plain

    resp = await client.get(fastapi_app.url_path_for("list_users_with_roles"))

    assert resp.status_code == status.HTTP_403_FORBIDDEN
