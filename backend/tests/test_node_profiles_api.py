"""Node profiles through the admin API: create, read back, change, delete, name conflicts and a missing profile."""

from __future__ import annotations

import uuid

from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from faden_backend.db.models.users import User, current_active_user

API = "/api/admin/system/node-profiles"


async def _superuser(dbsession: AsyncSession, fastapi_app: FastAPI) -> User:
    user = User(
        email=f"su-{uuid.uuid4().hex}@test.local", hashed_password="x",
        is_verified=True, is_active=True, is_superuser=True,
    )
    dbsession.add(user)
    await dbsession.flush()
    fastapi_app.dependency_overrides[current_active_user] = lambda: user
    return user


def _name() -> str:
    return f"profile-{uuid.uuid4().hex[:8]}"


async def test_a_profile_is_created_and_read_back(
    client: AsyncClient, fastapi_app: FastAPI, dbsession: AsyncSession
) -> None:
    await _superuser(dbsession, fastapi_app)
    name = _name()
    created = await client.post(API, json={
        "name": f"  {name} ", "description": "GPU machines", "update_config": {"window": "02:00"},
    })
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["name"] == name
    assert body["description"] == "GPU machines"
    assert body["update_config"] == {"window": "02:00"}
    assert body["gpu_config"] == {}
    assert body["created_at"] and body["updated_at"]

    read = await client.get(f"{API}/{body['id']}")
    assert read.status_code == 200, read.text
    assert read.json()["name"] == name
    listed = await client.get(API)
    assert name in {p["name"] for p in listed.json()}


async def test_a_profile_is_changed_and_keeps_what_was_not_sent(
    client: AsyncClient, fastapi_app: FastAPI, dbsession: AsyncSession
) -> None:
    await _superuser(dbsession, fastapi_app)
    created = (await client.post(API, json={"name": _name(), "description": "before",
                                            "runtime_config": {"a": 1}})).json()
    changed = await client.put(f"{API}/{created['id']}", json={"description": "after", "gpu_config": {"b": 2}})
    assert changed.status_code == 200, changed.text
    body = changed.json()
    assert body["description"] == "after"
    assert body["gpu_config"] == {"b": 2}
    assert body["runtime_config"] == {"a": 1}
    assert body["name"] == created["name"]
    again = (await client.get(f"{API}/{created['id']}")).json()
    assert again["description"] == "after"


async def test_only_one_profile_is_the_default(
    client: AsyncClient, fastapi_app: FastAPI, dbsession: AsyncSession
) -> None:
    await _superuser(dbsession, fastapi_app)
    first = (await client.post(API, json={"name": _name(), "is_default": True})).json()
    second = (await client.post(API, json={"name": _name()})).json()
    made = await client.put(f"{API}/{second['id']}", json={"is_default": True})
    assert made.status_code == 200, made.text
    assert made.json()["is_default"] is True
    assert (await client.get(f"{API}/{first['id']}")).json()["is_default"] is False


async def test_a_used_name_is_refused(
    client: AsyncClient, fastapi_app: FastAPI, dbsession: AsyncSession
) -> None:
    await _superuser(dbsession, fastapi_app)
    name = _name()
    first = (await client.post(API, json={"name": name})).json()
    twice = await client.post(API, json={"name": name})
    assert twice.status_code == 409, twice.text
    other = (await client.post(API, json={"name": _name()})).json()
    renamed = await client.put(f"{API}/{other['id']}", json={"name": name})
    assert renamed.status_code == 409, renamed.text
    same = await client.put(f"{API}/{first['id']}", json={"name": name, "description": "kept its name"})
    assert same.status_code == 200, same.text


async def test_a_missing_profile_is_not_found(
    client: AsyncClient, fastapi_app: FastAPI, dbsession: AsyncSession
) -> None:
    await _superuser(dbsession, fastapi_app)
    missing = await client.put(f"{API}/{uuid.uuid4()}", json={"description": "x"})
    assert missing.status_code == 404, missing.text
    assert (await client.get(f"{API}/{uuid.uuid4()}")).status_code == 404


async def test_a_profile_is_deleted(
    client: AsyncClient, fastapi_app: FastAPI, dbsession: AsyncSession
) -> None:
    await _superuser(dbsession, fastapi_app)
    created = (await client.post(API, json={"name": _name()})).json()
    deleted = await client.delete(f"{API}/{created['id']}")
    assert deleted.status_code == 204, deleted.text
    assert (await client.get(f"{API}/{created['id']}")).status_code == 404
    assert (await client.delete(f"{API}/{created['id']}")).status_code == 404
    reused = await client.post(API, json={"name": created["name"]})
    assert reused.status_code == 201, reused.text


async def test_without_the_permission_a_profile_is_neither_read_nor_changed(
    client: AsyncClient, fastapi_app: FastAPI, dbsession: AsyncSession
) -> None:
    await _superuser(dbsession, fastapi_app)
    created = (await client.post(API, json={"name": _name()})).json()
    user = User(
        email=f"user-{uuid.uuid4().hex}@test.local", hashed_password="x",
        is_verified=True, is_active=True, is_superuser=False,
    )
    dbsession.add(user)
    await dbsession.flush()
    fastapi_app.dependency_overrides[current_active_user] = lambda: user
    assert (await client.get(API)).status_code == 403
    assert (await client.post(API, json={"name": _name()})).status_code == 403
    assert (await client.put(f"{API}/{created['id']}", json={"description": "x"})).status_code == 403
    assert (await client.delete(f"{API}/{created['id']}")).status_code == 403
