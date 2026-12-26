"""Apps on other websites: CORS on the agent routes for the origins the backend lists (ASVS 5.0 V3.4.2)."""

from __future__ import annotations

from typing import Any

import pytest
from fastapi import FastAPI
from starlette.applications import Starlette
from starlette.responses import JSONResponse, StreamingResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from faden_gateway.web.middleware import app_origins
from faden_gateway.web.middleware.app_origins import AppOriginsCors, StoredOrigins, parse

LISTED = "https://cloud.example.org"


def _client() -> TestClient:
    async def chat(_request: object) -> StreamingResponse:
        async def chunks():  # noqa: ANN202
            yield b"data: 1\n\n"

        return StreamingResponse(chunks(), media_type="text/event-stream")

    async def models(_request: object) -> JSONResponse:
        return JSONResponse({"data": []})

    inner = Starlette(routes=[
        Route("/v1/agents/notes/chat/completions", chat, methods=["POST"]),
        Route("/v1/models", models),
    ])

    async def allowed() -> frozenset[str]:
        return frozenset({LISTED})

    return TestClient(AppOriginsCors(inner, allowed=allowed))


def test_a_listed_origin_gets_the_agent_routes_without_credentials() -> None:
    client = _client()
    preflight = client.options("/v1/agents/notes/chat/completions", headers={
        "Origin": LISTED, "Access-Control-Request-Method": "POST",
    })
    assert preflight.status_code == 204
    assert preflight.headers["access-control-allow-origin"] == LISTED
    assert "access-control-allow-credentials" not in preflight.headers
    answer = client.post("/v1/agents/notes/chat/completions", headers={"Origin": LISTED})
    assert answer.headers["access-control-allow-origin"] == LISTED
    assert "Origin" in answer.headers["vary"]
    assert answer.text == "data: 1\n\n"


def test_another_origin_and_other_routes_get_no_cors_header() -> None:
    client = _client()
    other = client.options("/v1/agents/notes/chat/completions", headers={
        "Origin": "https://evil.example.net", "Access-Control-Request-Method": "POST",
    })
    assert other.status_code == 403
    assert "access-control-allow-origin" not in other.headers
    models = client.get("/v1/models", headers={"Origin": LISTED})
    assert "access-control-allow-origin" not in models.headers


def test_the_stored_value_is_read_as_the_backend_stores_it() -> None:
    assert parse({"value": f"{LISTED}, http://localhost:3000"}) == {LISTED, "http://localhost:3000"}
    assert parse({"value": ""}) == frozenset()
    assert parse(None) == frozenset()


@pytest.mark.anyio
async def test_the_list_is_read_again_after_its_time_and_kept_when_the_database_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    answers: list[list[Any] | None] = [
        [{"key": "api.app_origins", "value_json": {"value": LISTED}}],
        None,
        [],
    ]
    calls: list[list[str]] = []

    async def read(keys: list[str]) -> list[Any] | None:
        calls.append(keys)
        return answers.pop(0)

    clock = [100.0]
    monkeypatch.setattr(app_origins.time, "monotonic", lambda: clock[0])
    stored = StoredOrigins(read)
    assert await stored() == {LISTED}
    assert await stored() == {LISTED}
    assert len(calls) == 1
    clock[0] += app_origins.REFRESH_S
    assert await stored() == {LISTED}  # the database could not be read: the last list stays
    clock[0] += app_origins.REFRESH_S
    assert await stored() == frozenset()  # no row: nothing is allowed
    assert calls == [["api.app_origins"]] * 3


def test_the_gateway_answers_outermost() -> None:
    from faden_gateway.settings import settings  # noqa: PLC0415
    from faden_gateway.web.middleware import register_security_middleware  # noqa: PLC0415

    app = FastAPI()
    register_security_middleware(app, settings)
    assert app.user_middleware[0].cls is AppOriginsCors


def test_the_older_cors_setting_cannot_add_credentials_on_the_agent_routes(monkeypatch: pytest.MonkeyPatch) -> None:
    """tls_edge_cors_origins answers with credentials; on /v1/agents/ only the app list answers, without them."""
    from types import SimpleNamespace  # noqa: PLC0415

    from faden_gateway.settings import settings  # noqa: PLC0415
    from faden_gateway.web.middleware import register_security_middleware  # noqa: PLC0415

    edge = SimpleNamespace(**{**settings.model_dump(), "tls_edge_cors_origins": LISTED})
    app = FastAPI()

    @app.get("/v1/agents/notes/profile")
    async def profile() -> dict[str, str]:
        return {"ok": "yes"}

    async def listed() -> frozenset[str]:
        return frozenset({LISTED})

    monkeypatch.setattr(app_origins, "StoredOrigins", lambda: listed)
    register_security_middleware(app, edge)
    client = TestClient(app)
    answer = client.get("/v1/agents/notes/profile", headers={"Origin": LISTED})
    assert answer.headers["access-control-allow-origin"] == LISTED
    assert "access-control-allow-credentials" not in answer.headers
    preflight = client.options("/v1/agents/notes/profile", headers={
        "Origin": LISTED, "Access-Control-Request-Method": "GET",
    })
    assert preflight.status_code == 204
    assert "access-control-allow-credentials" not in preflight.headers
