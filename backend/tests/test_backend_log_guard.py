"""Who may read the console's own log through the container and module log routes.

The console's log (``faden-backend``) holds the audit log's lines, with e-mail and IP addresses
(``services/audit/chain.py``, ``_copy``); its task worker runs the same code. ASVS 5.0 V8.2.2.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession
from starlette import status

from faden_backend.db.dao.rbac_dao import RbacDAO
from faden_backend.db.models.users import User, current_active_user
from faden_backend.services.core_modules import register_core_modules
from faden_backend.services.module_registry import module_registry
from faden_backend.web.api.admin.dependencies import get_docker

_CONSOLE = ("faden-backend", "faden-backend-worker")


def _docker(name: str) -> MagicMock:
    """Docker with the one container *name*, whose log holds an audit line."""
    docker = MagicMock()
    full_id = uuid.uuid4().hex * 2
    docker.inspect_container = AsyncMock(return_value={"Id": full_id, "Name": f"/{name}"})
    docker.list_containers = AsyncMock(return_value=[{"Id": full_id, "Names": [f"/{name}"]}])
    docker.streamed = []

    async def logs(container_id: str, tail: int = 100, follow: bool = False) -> AsyncIterator[str]:
        docker.streamed.append((container_id, follow))
        yield 'AUDIT {"actor_email":"pat@example.com","ip":"192.0.2.7"}\n'

    docker.logs = logs
    return docker


async def _user(db: AsyncSession, *roles: str, superuser: bool = False) -> User:
    user = User(
        id=uuid.uuid4(), email=f"log-{uuid.uuid4().hex[:8]}@example.com", hashed_password="x",  # noqa: S106
        is_active=True, is_superuser=superuser, is_verified=True,
    )
    db.add(user)
    await db.flush()
    rbac = RbacDAO(db)
    await rbac.seed_defaults()
    for role in roles:
        await rbac.assign_role(user.id, (await rbac.get_role_by_name(role)).id)
    return user


def _as(app: FastAPI, user: User, docker: MagicMock) -> None:
    app.dependency_overrides[current_active_user] = lambda: user
    app.dependency_overrides[get_docker] = lambda: docker


@pytest.mark.parametrize("follow", [False, True])
@pytest.mark.parametrize("name", _CONSOLE)
@pytest.mark.parametrize("role", ["viewer", "operator"])
async def test_a_viewer_or_operator_gets_no_log_of_the_console(  # noqa: PLR0917 - parameters and fixtures
    role: str, name: str, follow: bool, fastapi_app: FastAPI, client: AsyncClient, dbsession: AsyncSession,
) -> None:
    # The audit lines in the console's log are for administrators and auditors.
    docker = _docker(name)
    _as(fastapi_app, await _user(dbsession, role), docker)
    url = fastapi_app.url_path_for("container_logs", container_id=name)
    refused = await client.get(url, params={"follow": str(follow).lower()})
    assert refused.status_code == status.HTTP_403_FORBIDDEN, refused.text
    assert docker.streamed == []


async def test_an_administrator_gets_the_log_of_the_console(
    fastapi_app: FastAPI, client: AsyncClient, dbsession: AsyncSession,
) -> None:
    # The audit lines in the console's log are for administrators and auditors: the refusals above are by role.
    docker = _docker("faden-backend")
    _as(fastapi_app, await _user(dbsession, superuser=True), docker)
    shown = await client.get(fastapi_app.url_path_for("container_logs", container_id="faden-backend"))
    assert shown.status_code == status.HTTP_200_OK, shown.text
    assert "AUDIT {" in shown.text


async def test_a_modules_log_route_reaches_no_console_container(
    fastapi_app: FastAPI, client: AsyncClient, dbsession: AsyncSession,
) -> None:
    # The audit lines in the console's log are for administrators and auditors, not for modules:manage alone.
    rbac = RbacDAO(dbsession)
    await rbac.seed_defaults()
    manage = [p.id for p in await rbac.list_permissions() if (p.resource, p.action) == ("modules", "manage")]
    role = await rbac.create_role(f"modules-only-{uuid.uuid4().hex[:6]}", None, manage)
    user = await _user(dbsession)
    await rbac.assign_role(user.id, role.id)
    register_core_modules()
    modules = module_registry.list_modules()
    assert any(mod.container_names for mod in modules)
    for name in _CONSOLE:
        docker = _docker(name)
        _as(fastapi_app, user, docker)
        for mod in modules:
            url = fastapi_app.url_path_for("module_container_logs", name=mod.name, container_name=name)
            refused = await client.get(url)
            expected = status.HTTP_400_BAD_REQUEST if mod.module_type == "plugin" else status.HTTP_404_NOT_FOUND
            assert refused.status_code == expected, (mod.name, name, refused.text)
        assert docker.streamed == []
        docker.list_containers.assert_not_awaited()

    own = next(mod for mod in modules if mod.container_names)
    docker = _docker(own.container_names[0])
    _as(fastapi_app, user, docker)
    url = fastapi_app.url_path_for("module_container_logs", name=own.name, container_name=own.container_names[0])
    assert (await client.get(url)).status_code == status.HTTP_200_OK
