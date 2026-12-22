"""The backend's service token lets it in; nothing else does.

On the admin routes and the internal ones alike. A signed-in person's own token
is not accepted on the admin routes: they check no role, and a stdio server
starts a program. With no service token configured, every call is refused, in
the development environment too (ASVS 5.0 V13.2.1, V13.3.1).

The token is compared in constant time (``hmac.compare_digest``), as the
backend and the other modules compare theirs: ``==`` stops at the first byte
that differs.
"""

from __future__ import annotations

import re
from types import SimpleNamespace

import jwt
import pytest
from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from fastapi.testclient import TestClient

from faden_mcp.settings import settings
from faden_mcp.web.api import auth
from faden_mcp.web.application import get_app

TOKEN = "s3rvice-t0ken"  # noqa: S105 - a test value


@pytest.fixture(autouse=True)
def _token(monkeypatch: pytest.MonkeyPatch) -> None:
    """A service token of the test's own."""
    monkeypatch.setattr(settings, "service_token", TOKEN)


def _bearer(token: str) -> HTTPAuthorizationCredentials:
    return HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)


def _request(token: str) -> SimpleNamespace:
    return SimpleNamespace(headers={"authorization": f"Bearer {token}"})


@pytest.mark.asyncio
async def test_the_service_token_is_the_backend() -> None:
    """On the admin routes and the internal ones."""
    context = await auth.get_auth_context(_bearer(TOKEN))
    assert (context.user_id, context.tenant_id) == ("service", "default")
    await auth.verify_service_token(_request(TOKEN))  # type: ignore[arg-type]


@pytest.mark.parametrize("token", [TOKEN[:-1], TOKEN + "x", "s3rvice-t0kën"])
@pytest.mark.asyncio
async def test_another_token_is_not(token: str) -> None:
    """Shorter, longer, not ASCII."""
    with pytest.raises(HTTPException) as refused:
        await auth.verify_service_token(_request(token))  # type: ignore[arg-type]
    assert refused.value.status_code == 403
    with pytest.raises(HTTPException) as refused:
        await auth.get_auth_context(_bearer(token))
    assert refused.value.status_code == 403


@pytest.mark.asyncio
async def test_no_token_is_not() -> None:
    """An empty bearer token, or none at all."""
    for headers in ({"authorization": "Bearer "}, {"authorization": "Basic x"}, {}):
        with pytest.raises(HTTPException) as refused:
            await auth.verify_service_token(SimpleNamespace(headers=headers))  # type: ignore[arg-type]
        assert refused.value.status_code == 401
    with pytest.raises(HTTPException) as refused:
        await auth.get_auth_context(None)
    assert refused.value.status_code == 401


@pytest.mark.asyncio
async def test_a_persons_signed_token_is_not() -> None:
    """A JWT with a subject, signed with any secret, opens no admin route."""
    person = jwt.encode({"sub": "someone", "tenant_id": "default"}, "a" * 32)
    with pytest.raises(HTTPException) as refused:
        await auth.get_auth_context(_bearer(person))
    assert refused.value.status_code == 403


@pytest.mark.parametrize("environment", ["dev", "prod"])
@pytest.mark.asyncio
async def test_with_no_service_token_set_every_call_is_refused(
    monkeypatch: pytest.MonkeyPatch, environment: str,
) -> None:
    """An empty configured token matches nothing, and lets nothing through."""
    monkeypatch.setattr(settings, "service_token", "")
    monkeypatch.setattr(settings, "environment", environment)
    for token in ("anything", ""):
        with pytest.raises(HTTPException) as refused:
            await auth.get_auth_context(_bearer(token))
        assert refused.value.status_code == 503
        with pytest.raises(HTTPException) as refused:
            await auth.verify_service_token(_request(token))  # type: ignore[arg-type]
        assert refused.value.status_code == 503
    with pytest.raises(HTTPException) as refused:
        await auth.verify_service_token(SimpleNamespace(headers={}))  # type: ignore[arg-type]
    assert refused.value.status_code == 503


def test_every_admin_and_internal_route_asks_for_the_token() -> None:
    """No route under /api/admin or /api/internal answers a call without it."""
    app = get_app()
    paths = app.openapi()["paths"]
    called = 0
    client = TestClient(app, raise_server_exceptions=False)
    for path, methods in paths.items():
        if not path.startswith(("/api/admin/", "/api/internal/")):
            continue
        url = re.sub(r"\{[^}]+\}", "00000000-0000-0000-0000-000000000001", path)
        for method in methods:
            answer = client.request(method.upper(), url, json={})
            assert answer.status_code == 401, (method, path, answer.status_code)
            answer = client.request(
                method.upper(), url, json={}, headers={"Authorization": "Bearer x"},
            )
            assert answer.status_code == 403, (method, path, answer.status_code)
            called += 1
    assert called > 10
