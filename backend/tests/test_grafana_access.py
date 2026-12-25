"""Grafana and the API docs are behind the console's login.

Grafana's anonymous viewer may query any data source (``/grafana/api/ds/query``),
and with nothing in front of it, whoever reached the console's port read
every log in Loki and every metric in Prometheus -- tested on the release VM
with no credentials at all, 2026-09-30. nginx now asks the backend before
every ``/grafana/`` request (``shared/nginx/locations.conf``).

Grafana reads Loki as it is stored, past the log viewer's limits and with the
backend's audit lines, so it needs ``observability:read``, ``logs:read`` and
``audit:read`` (ASVS 5.0 V8.2.2). The API docs list routes only and keep their
own check, ``observability:read``.
"""

from __future__ import annotations

import re
import uuid
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from faden_backend.db.dao.rbac_dao import _DEFAULT_ROLES, RbacDAO
from faden_backend.db.models.users import User, current_active_user

pytestmark = pytest.mark.anyio()

OBSERVABILITY = ("observability", "read")
LOGS = ("logs", "read")
AUDIT = ("audit", "read")
LOCATIONS = Path(__file__).resolve().parents[2] / "shared" / "nginx" / "locations.conf"


@pytest.fixture
def clean_overrides(fastapi_app: FastAPI) -> Any:
    yield fastapi_app
    fastapi_app.dependency_overrides.pop(current_active_user, None)
    fastapi_app.dependency_overrides.pop(RbacDAO, None)


def _sign_in(app: FastAPI, grants: set[tuple[str, str]]) -> None:
    """A console session, not a superuser, whose roles grant exactly *grants*."""
    user = MagicMock(spec=User)
    user.id = uuid.uuid4()
    user.is_active = user.is_verified = True
    user.is_superuser = False

    async def has_permission(_user_id: uuid.UUID, resource: str, action: str) -> bool:
        return (resource, action) in grants

    dao = MagicMock(spec=RbacDAO)
    dao.has_permission = AsyncMock(side_effect=has_permission)
    app.dependency_overrides[current_active_user] = lambda: user
    app.dependency_overrides[RbacDAO] = lambda: dao


@pytest.mark.parametrize("route", ["observability_grafana_access", "observability_docs_access"])
async def test_no_session_is_turned_away(fastapi_app: FastAPI, client: AsyncClient, route: str) -> None:
    response = await client.get(fastapi_app.url_path_for(route))
    assert response.status_code == 401


@pytest.mark.parametrize("route", ["observability_grafana_access", "observability_docs_access"])
async def test_a_superuser_passes(
    fastapi_app: FastAPI, client: AsyncClient, dbsession: AsyncSession, route: str,
) -> None:
    admin = User(
        email=f"{route}@example.com", hashed_password="x", is_active=True, is_superuser=True, is_verified=True,
    )
    dbsession.add(admin)
    await dbsession.flush()
    fastapi_app.dependency_overrides[current_active_user] = lambda: admin
    try:
        response = await client.get(fastapi_app.url_path_for(route))
    finally:
        fastapi_app.dependency_overrides.pop(current_active_user, None)
    assert response.status_code == 204


@pytest.mark.parametrize(
    ("grants", "status"),
    [
        (set(), 403),
        ({OBSERVABILITY}, 403),
        ({OBSERVABILITY, LOGS}, 403),
        ({OBSERVABILITY, AUDIT}, 403),
        ({LOGS, AUDIT}, 403),
        ({OBSERVABILITY, LOGS, AUDIT}, 204),
    ],
)
async def test_grafana_needs_observability_logs_and_audit_read(
    clean_overrides: FastAPI, client: AsyncClient, grants: set[tuple[str, str]], status: int,
) -> None:
    _sign_in(clean_overrides, grants)
    response = await client.get(clean_overrides.url_path_for("observability_grafana_access"))
    assert response.status_code == status


@pytest.mark.parametrize(
    ("grants", "status"),
    [
        (set(), 403),
        ({LOGS, AUDIT}, 403),
        ({OBSERVABILITY}, 204),
    ],
)
async def test_the_api_docs_need_observability_read(
    clean_overrides: FastAPI, client: AsyncClient, grants: set[tuple[str, str]], status: int,
) -> None:
    _sign_in(clean_overrides, grants)
    response = await client.get(clean_overrides.url_path_for("observability_docs_access"))
    assert response.status_code == status


def test_the_built_in_administrator_role_still_reaches_grafana() -> None:
    admin = _DEFAULT_ROLES["admin"]
    for resource, action in (OBSERVABILITY, LOGS, AUDIT):
        assert action in admin.get(resource, []), (resource, action)


def _auth_request(conf: str, location: str) -> str:
    block = conf.split(location + " {", 1)[1].split("\n}", 1)[0]
    found = re.findall(r"^\s*auth_request\s+(\S+);", block, flags=re.MULTILINE)
    assert len(found) == 1, (location, found)
    return found[0]


def test_nginx_asks_each_check_where_the_backend_answers(fastapi_app: FastAPI) -> None:
    conf = LOCATIONS.read_text(encoding="utf-8").replace("\r\n", "\n")
    assert _auth_request(conf, "location /grafana/") == "/_console_access/grafana"
    assert _auth_request(conf, "location ~ ^/api/(docs|redoc|openapi\\.json)$") == "/_console_access/docs"
    assert _auth_request(conf, "location /gateway-docs/") == "/_console_access/docs"
    for check, route in (
        ("/_console_access/grafana", "observability_grafana_access"),
        ("/_console_access/docs", "observability_docs_access"),
    ):
        block = conf.split(f"location = {check} {{", 1)[1].split("\n}", 1)[0]
        assert "internal;" in block
        assert f"proxy_pass $backend{fastapi_app.url_path_for(route)};" in block
