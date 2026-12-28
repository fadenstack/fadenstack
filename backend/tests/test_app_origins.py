"""Apps on other websites: the allowed origins and the CORS answers on the app routes (ASVS 5.0 V3.4.2)."""

from __future__ import annotations

from typing import Any

import pytest
from starlette.applications import Starlette
from starlette.responses import JSONResponse, PlainTextResponse, StreamingResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from faden_backend.services.system_settings.registry import registry_by_key, validate_value
from faden_backend.tools.admin import _cli_value
from faden_backend.web.app_origins import (
    APP_ROUTES,
    ORIGINS,
    AppOriginsCors,
    canonical_origin,
    check_app_origins,
)

LISTED = "https://cloud.example.org"


class TestCanonicalOrigin:
    @pytest.mark.parametrize(
        ("raw", "origin"),
        [
            ("https://cloud.example.org", "https://cloud.example.org"),
            ("HTTPS://Cloud.Example.org/", "https://cloud.example.org"),
            ("https://cloud.example.org:443", "https://cloud.example.org"),
            ("https://cloud.example.org:8443", "https://cloud.example.org:8443"),
            ("https://10.88.10.5", "https://10.88.10.5"),
            ("https://[2001:db8::1]:8443", "https://[2001:db8::1]:8443"),
            ("http://localhost:3000", "http://localhost:3000"),
            ("http://127.0.0.1:8080", "http://127.0.0.1:8080"),
            ("http://[::1]", "http://[::1]"),
        ],
    )
    def test_an_exact_origin_is_written_as_a_browser_sends_it(self, raw: str, origin: str) -> None:
        assert canonical_origin(raw) == origin

    @pytest.mark.parametrize(
        "raw",
        [
            "",
            "*",
            "https://*.example.org",
            "https://cloud.example.org/apps",
            "https://cloud.example.org/?a=1",
            "https://cloud.example.org/#x",
            "https://user:pw@cloud.example.org",
            "http://cloud.example.org",
            "http://10.88.10.5",
            "ftp://cloud.example.org",
            "cloud.example.org",
            "null",
            "https://",
            "https://bad_host.example.org",
            "https://cloud.example.org:99999",
        ],
    )
    def test_anything_but_one_exact_origin_is_refused(self, raw: str) -> None:
        with pytest.raises(ValueError):
            canonical_origin(raw)


class TestTheSetting:
    def test_it_is_registered_live_with_its_check(self) -> None:
        defn = registry_by_key()["api.app_origins"]
        assert defn.default == ""
        assert not defn.is_secret
        assert validate_value(defn, f"{LISTED},http://localhost:3000") == f"{LISTED},http://localhost:3000"

    @pytest.mark.parametrize(
        "value",
        [
            "https://*.example.org",
            "https://Cloud.example.org",
            "https://cloud.example.org/",
            f"{LISTED},{LISTED}",
            ",".join(f"https://h{i}.example.org" for i in range(51)),
        ],
    )
    def test_a_value_that_is_not_a_list_of_exact_origins_is_refused(self, value: str) -> None:
        with pytest.raises(ValueError):
            check_app_origins(value)

    def test_the_cli_sets_it_through_the_same_check(self) -> None:
        assert _cli_value("api.app_origins", LISTED) == (LISTED, None)
        value, problem = _cli_value("api.app_origins", "https://*.example.org")
        assert value is None
        assert problem


def _app() -> TestClient:
    async def health(_request: object) -> JSONResponse:
        return JSONResponse({"status": "ok"})

    async def stream(_request: object) -> StreamingResponse:
        async def chunks():  # noqa: ANN202
            yield b"data: 1\n\n"
            yield b"data: 2\n\n"

        return StreamingResponse(chunks(), media_type="text/event-stream")

    async def admin(_request: object) -> PlainTextResponse:
        return PlainTextResponse("admin")

    inner = Starlette(routes=[
        Route("/api/health", health),
        Route("/api/agent-tokens", stream, methods=["POST"]),
        Route("/api/admin/users", admin),
    ])

    async def allowed() -> frozenset[str]:
        return frozenset({LISTED})

    return TestClient(AppOriginsCors(inner, allowed=allowed))


def _preflight(client: TestClient, path: str, origin: str, method: str = "POST"):  # noqa: ANN202
    return client.options(path, headers={
        "Origin": origin,
        "Access-Control-Request-Method": method,
        "Access-Control-Request-Headers": "authorization, content-type",
    })


class TestTheCorsAnswers:
    def test_a_listed_origin_gets_its_preflight_answered_without_credentials(self) -> None:
        response = _preflight(_app(), "/api/agent-tokens", LISTED)
        assert response.status_code == 204
        assert response.headers["access-control-allow-origin"] == LISTED
        assert "POST" in response.headers["access-control-allow-methods"]
        assert "Authorization" in response.headers["access-control-allow-headers"]
        assert "Origin" in response.headers["vary"]
        assert "access-control-allow-credentials" not in response.headers

    def test_another_origin_gets_no_cors_header(self) -> None:
        response = _preflight(_app(), "/api/agent-tokens", "https://evil.example.net")
        assert response.status_code == 403
        assert "access-control-allow-origin" not in response.headers

    def test_a_method_outside_the_list_is_refused(self) -> None:
        response = _preflight(_app(), "/api/agent-tokens", LISTED, method="TRACE")
        assert response.status_code == 403
        assert "access-control-allow-origin" not in response.headers

    def test_a_listed_origin_is_named_on_the_answer(self) -> None:
        response = _app().get("/api/health", headers={"Origin": LISTED})
        assert response.status_code == 200
        assert response.headers["access-control-allow-origin"] == LISTED
        assert "Origin" in response.headers["vary"]
        assert "access-control-allow-credentials" not in response.headers

    def test_a_streamed_answer_names_it_too(self) -> None:
        response = _app().post("/api/agent-tokens", headers={"Origin": LISTED})
        assert response.status_code == 200
        assert response.headers["access-control-allow-origin"] == LISTED
        assert response.text == "data: 1\n\ndata: 2\n\n"

    def test_another_origin_is_not_named(self) -> None:
        response = _app().get("/api/health", headers={"Origin": "https://evil.example.net"})
        assert response.status_code == 200
        assert "access-control-allow-origin" not in response.headers
        assert "Origin" in response.headers["vary"]

    def test_the_console_and_admin_routes_never_answer_cross_site(self) -> None:
        client = _app()
        response = client.get("/api/admin/users", headers={"Origin": LISTED})
        assert "access-control-allow-origin" not in response.headers
        preflight = _preflight(client, "/api/admin/users", LISTED, method="GET")
        assert "access-control-allow-origin" not in preflight.headers
        assert preflight.status_code != 204

    def test_a_request_without_origin_passes_untouched(self) -> None:
        response = _app().get("/api/health")
        assert "access-control-allow-origin" not in response.headers
        assert "vary" not in response.headers

    def test_only_the_app_routes_are_covered(self) -> None:
        assert APP_ROUTES == {
            "/api/health",
            "/api/auth/jwt/login",
            "/api/agent-tokens",
            "/api/agent-tokens/refresh",
            "/api/agent-tokens/revoke",
            "/api/agent-tokens/pairings",
            "/api/agent-tokens/pairings/token",
        }


def test_the_backend_answers_outermost_but_for_the_runtimes_network_check() -> None:
    """That check stays outermost (web/middleware.py); it answers no browser of a listed website."""
    from faden_backend.web.application import get_app  # noqa: PLC0415
    from faden_backend.web.middleware import RuntimesNetworkMiddleware  # noqa: PLC0415

    app = get_app()
    assert [m.cls for m in app.user_middleware[:2]] == [RuntimesNetworkMiddleware, AppOriginsCors]


@pytest.mark.anyio
async def test_a_listed_origin_reaches_the_sign_in_through_the_whole_stack(
    client: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without a cookie the sign-in is no cross-site risk: the CSRF check lets it through, and the origin is named."""
    monkeypatch.setattr(ORIGINS, "value", LISTED)
    preflight = await client.options("/api/auth/jwt/login", headers={
        "Origin": LISTED, "Access-Control-Request-Method": "POST",
    })
    assert preflight.status_code == 204
    response = await client.post(
        "/api/auth/jwt/login",
        data={"username": "nobody@example.com", "password": "wrong-password-1"},
        headers={"Origin": LISTED},
    )
    assert response.status_code == 400  # wrong password: answered, not refused as cross-site
    assert response.headers["access-control-allow-origin"] == LISTED
    assert "access-control-allow-credentials" not in response.headers


@pytest.mark.anyio
async def test_a_listed_origin_gets_nothing_on_the_admin_api(client: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ORIGINS, "value", LISTED)
    response = await client.get("/api/admin/system/settings/schema", headers={"Origin": LISTED})
    assert "access-control-allow-origin" not in response.headers


@pytest.mark.anyio
async def test_a_cookie_from_a_listed_origin_still_meets_the_cross_site_check(
    client: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A listed origin is no way around the cookie's protection: refused, and never with credentials."""
    monkeypatch.setattr(ORIGINS, "value", LISTED)
    client.cookies.set("fapiauth", "a-session")
    response = await client.post("/api/agent-tokens", json={}, headers={"Origin": LISTED})
    assert response.status_code == 403
    assert "access-control-allow-credentials" not in response.headers


@pytest.mark.parametrize(
    "path", ["/api/health/", "/api/healthz", "/api/agent-tokens/mine", "/api/agent-tokens/pairings/approve"],
)
def test_routes_next_to_the_app_routes_are_not_covered(path: str) -> None:
    """Exact paths only: a trailing slash, a longer name or a console route of the same family gets no CORS."""
    response = _app().get(path, headers={"Origin": LISTED}, follow_redirects=False)
    assert "access-control-allow-origin" not in response.headers


def test_an_emptied_list_allows_nothing_whatever_the_environment_says(monkeypatch: pytest.MonkeyPatch) -> None:
    from faden_backend.services.system_settings.runtime_mapping import runtime_target  # noqa: PLC0415
    from faden_backend.settings import settings  # noqa: PLC0415

    monkeypatch.setenv("FADEN_BACKEND_APP_ORIGINS", LISTED)
    assert runtime_target("api.app_origins") is ORIGINS
    assert not hasattr(settings, "app_origins")
