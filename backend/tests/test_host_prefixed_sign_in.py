"""Over HTTPS the sign-in cookie is ``__Host-fapiauth`` (ASVS 5.0 V3.3.1).

A ``__Host-`` cookie is kept by a browser only when it is Secure, has
``Path=/`` and names no ``Domain``, so a neighbouring host cannot plant one.
The routes keep reading ``fapiauth``: ``HostPrefixedSignInMiddleware`` hands
the prefixed cookie on under that name, outside the CSRF check.
"""

from __future__ import annotations

from typing import Any

import pytest
from fastapi import FastAPI
from fastapi_users.password import PasswordHelper
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import cookie_parser

from faden_backend.db.models.users import User, get_jwt_strategy
from faden_backend.settings import settings
from faden_backend.web.middleware import (
    HostPrefixedSignInMiddleware,
    _handed_on,
    _prefixed,
)
from faden_backend.web.origin import CsrfMiddleware
from tests.test_api_tokens import _user

PASSWORD = "the-sign-in-password"  # noqa: S105


@pytest.fixture(autouse=True)
def _secret() -> None:
    if not settings.users_secret:
        object.__setattr__(settings, "users_secret", "test-host-prefix-secret-0123456789abcdef")


async def _person(db: AsyncSession) -> User:
    user = await _user(db, admin=False)
    user.hashed_password = PasswordHelper().hash(PASSWORD)
    await db.flush()
    return user


def _https(app: FastAPI) -> AsyncClient:
    """The app as reached over HTTPS behind nginx (uvicorn trusts X-Forwarded-Proto)."""
    return AsyncClient(transport=ASGITransport(app), base_url="https://test", timeout=5.0)


def _set_cookies(response: Any) -> list[str]:
    return response.headers.get_list("set-cookie")


def test_the_request_hands_the_prefixed_cookie_on_and_drops_a_plain_one() -> None:
    headers = [
        (b"host", b"test"),
        (b"cookie", b"theme=dark; fapiauth=planted; __Host-fapiauth=real"),
        (b"cookie", b"fapiauth=only"),
    ]
    out, had_plain = _handed_on(headers)
    assert out == [(b"host", b"test"), (b"cookie", b"theme=dark; fapiauth=real")]
    assert had_plain is True
    assert _handed_on([(b"cookie", b"theme=dark")]) == ([(b"cookie", b"theme=dark")], False)


@pytest.mark.parametrize("pad", [b" ", b"\t", b"\xa0", b"\x85", b"\x1c", b"\x1f"])
def test_no_padding_gets_a_plain_cookie_past_the_prefix(pad: bytes) -> None:
    """A neighbouring host's ``<pad>fapiauth`` is read by Starlette as ``fapiauth``: it is dropped."""
    sent = b"__Host-fapiauth=VICTIM; " + pad + b"fapiauth" + pad + b"=ATTACKER"
    out, had_plain = _handed_on([(b"cookie", sent)])
    assert had_plain is True
    assert cookie_parser(out[0][1].decode("latin-1")) == {"fapiauth": "VICTIM"}
    out, _ = _handed_on([(b"cookie", b"__Host-fapiauth" + pad + b"=REAL")])
    assert cookie_parser(out[0][1].decode("latin-1")) == {"fapiauth": "REAL"}


def test_only_the_sign_in_cookie_at_path_root_without_a_domain_is_renamed() -> None:
    assert _prefixed(b"fapiauth=t; HttpOnly; Max-Age=60; Path=/; SameSite=lax") == (
        b"__Host-fapiauth=t; HttpOnly; Max-Age=60; Path=/; SameSite=lax; Secure"
    )
    assert _prefixed(b"fapiauth=t; Path=/; Secure") == b"__Host-fapiauth=t; Path=/; Secure"
    for kept in (
        b"theme=dark; Path=/",
        b"fapiauth=t; Domain=example.com; Path=/",
        b"fapiauth=t; Path=/api",
        b"fapiauthx=t; Path=/",
    ):
        assert _prefixed(kept) == kept


def test_it_runs_outside_the_csrf_check(fastapi_app: FastAPI) -> None:
    """The CSRF check must see the cookie by the name the routes read."""
    order = [m.cls for m in fastapi_app.user_middleware]  # outermost first
    assert order.index(HostPrefixedSignInMiddleware) < order.index(CsrfMiddleware)


@pytest.mark.anyio
async def test_over_https_the_sign_in_is_host_prefixed_end_to_end(
    fastapi_app: FastAPI, dbsession: AsyncSession,
) -> None:
    """Login sets __Host-fapiauth, it signs in, and logout takes it away."""
    person = await _person(dbsession)
    form = {"username": person.email, "password": PASSWORD}
    async with _https(fastapi_app) as https:
        login = await https.post("/api/auth/cookie/login", data=form)
        assert login.status_code == 204, login.text
        [cookie] = _set_cookies(login)
        attributes = [part.strip().lower() for part in cookie.split(";")]
        assert cookie.startswith("__Host-fapiauth=")
        assert {"secure", "path=/", "httponly"} <= set(attributes)
        assert not any(a.startswith("domain=") for a in attributes)

        token = cookie.split(";", 1)[0].split("=", 1)[1]
        signed_in = {"Cookie": f"__Host-fapiauth={token}"}
        assert (await https.get("/api/users/me", headers=signed_in)).status_code == 200

        logout = await https.post("/api/auth/cookie/logout", headers={**signed_in, "Origin": "https://test"})
        assert logout.status_code == 204, logout.text
        [gone] = _set_cookies(logout)
        assert gone.startswith("__Host-fapiauth=") and "max-age=0" in gone.lower()


@pytest.mark.anyio
async def test_over_https_a_plain_cookie_signs_nobody_in_and_is_taken_out(
    fastapi_app: FastAPI, dbsession: AsyncSession,
) -> None:
    """A cookie a neighbouring host or plain HTTP set: ignored, then expired."""
    token = await get_jwt_strategy().write_token(await _person(dbsession))
    async with _https(fastapi_app) as https:
        r = await https.get("/api/users/me", headers={"Cookie": f"fapiauth={token}"})
    assert r.status_code == 401
    assert any(c.startswith("fapiauth=") and "max-age=0" in c.lower() for c in _set_cookies(r))


@pytest.mark.anyio
async def test_over_https_a_page_of_another_site_is_still_refused(
    fastapi_app: FastAPI, dbsession: AsyncSession,
) -> None:
    """The prefixed cookie alone signs in, so the Origin is checked as before."""
    token = await get_jwt_strategy().write_token(await _person(dbsession))
    signed_in = {"Cookie": f"__Host-fapiauth={token}"}
    async with _https(fastapi_app) as https:
        refused = await https.post(
            "/api/auth/cookie/logout", headers={**signed_in, "Origin": "https://evil.example"},
        )
        assert refused.status_code == 403, refused.text
        assert (await https.get("/api/users/me", headers=signed_in)).status_code == 200


@pytest.mark.anyio
async def test_over_plain_http_nothing_changes(client: AsyncClient, dbsession: AsyncSession) -> None:
    """Browsers keep no __Host- cookie over HTTP: the plain name signs in there."""
    person = await _person(dbsession)
    login = await client.post("/api/auth/cookie/login", data={"username": person.email, "password": PASSWORD})
    assert login.status_code == 204, login.text
    [cookie] = _set_cookies(login)
    assert cookie.startswith("fapiauth=")
    token = await get_jwt_strategy().write_token(person)
    assert (await client.get("/api/users/me", headers={"Cookie": f"fapiauth={token}"})).status_code == 200
    assert (await client.get("/api/users/me", headers={"Cookie": f"__Host-fapiauth={token}"})).status_code == 401


@pytest.mark.anyio
async def test_a_websocket_over_wss_gets_the_cookie_by_its_name() -> None:
    """The log stream reads ``fapiauth`` from the handshake."""
    seen: list[Any] = []

    async def app(scope: Any, _receive: Any, _send: Any) -> None:
        seen.append(dict(scope["headers"]).get(b"cookie"))

    middleware = HostPrefixedSignInMiddleware(app)
    for scheme, expected in (("wss", b"fapiauth=real"), ("ws", b"fapiauth=planted; __Host-fapiauth=real")):
        scope = {
            "type": "websocket",
            "scheme": scheme,
            "headers": [(b"cookie", b"fapiauth=planted; __Host-fapiauth=real")],
        }
        await middleware(scope, None, None)  # type: ignore[arg-type]
        assert seen.pop() == expected
