"""The backend sends Loki's token on every request: Loki's gate asks for it (shared/gate/bearer.conf).

Loki has no sign-in of its own (ASVS 5.0 V13.2.1). The gate asks every request for FADEN_LOKI_TOKEN, which only
the server's own services hold: the backend (the logs page, its live tail, the machines' pushes), Grafana and
Alloy. A machine pushes through the backend.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any, Self

import httpx
import pytest
from fastapi import FastAPI
from httpx import AsyncClient

from faden_backend.settings import settings
from faden_backend.web.api.logs import views as logs_views
from faden_backend.web.api.node_files import views as node_views

TOKEN = "gate-token-for-the-test"  # noqa: S105 - not a secret


def test_without_a_token_nothing_is_sent(monkeypatch: pytest.MonkeyPatch) -> None:
    """A bare Loki without the gate (development) takes requests without the header."""
    monkeypatch.setattr(settings, "loki_token", "")
    assert logs_views.loki_headers() == {}
    monkeypatch.setattr(settings, "loki_token", "  ")
    assert logs_views.loki_headers() == {}


def test_with_a_token_every_request_carries_it(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "loki_token", f" {TOKEN}\n")
    assert logs_views.loki_headers() == {"Authorization": f"Bearer {TOKEN}"}


@pytest.mark.anyio()
async def test_the_logs_page_asks_loki_with_the_token(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[httpx.Request] = []

    def loki(request: httpx.Request) -> httpx.Response:
        asked.append(request)
        return httpx.Response(200, json={"status": "success", "data": []})

    monkeypatch.setattr(settings, "loki_token", TOKEN)
    monkeypatch.setattr(settings, "loki_base_url", "http://faden-loki:3100")
    monkeypatch.setattr(logs_views, "_loki_client", httpx.AsyncClient(transport=httpx.MockTransport(loki)))
    try:
        answer = await logs_views._request_loki_json("/loki/api/v1/labels")
    finally:
        monkeypatch.setattr(logs_views, "_loki_client", None)
    assert answer["status"] == "success"
    assert asked[0].headers["Authorization"] == f"Bearer {TOKEN}"
    assert str(asked[0].url) == "http://faden-loki:3100/loki/api/v1/labels"


class _Loki:
    """Loki's end of the live tail: one frame, then closed."""

    def __init__(self, frames: list[str]) -> None:
        self._frames = frames

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_: object) -> bool:
        return False

    def __aiter__(self) -> Any:
        return self._each()

    async def _each(self) -> Any:
        for frame in self._frames:
            yield frame


class _Browser:
    cookies: dict[str, str] = {"fapiauth": "session"}  # noqa: RUF012 - a stand-in

    def __init__(self) -> None:
        self.sent: list[str] = []

    async def accept(self) -> None:
        return None

    async def send_text(self, text: str) -> None:
        self.sent.append(text)

    async def close(self, code: int = 1000, reason: str = "") -> None:
        return None


@pytest.mark.anyio()
async def test_the_live_tail_opens_loki_with_the_token(monkeypatch: pytest.MonkeyPatch) -> None:
    opened: dict[str, Any] = {}

    def connect(url: str, **kwargs: Any) -> _Loki:
        opened.update(kwargs, url=url)
        return _Loki(['{"streams": []}'])

    async def signed_in(_: object) -> object:
        return SimpleNamespace(id="u1")

    async def may_read_audit(*_: object) -> bool:
        return True

    async def recheck(*_: object, **__: object) -> None:
        await asyncio.sleep(3600)

    monkeypatch.setattr(settings, "loki_token", TOKEN)
    monkeypatch.setattr(settings, "loki_base_url", "http://faden-loki:3100")
    monkeypatch.setattr(logs_views, "_ws_authenticate", signed_in)
    monkeypatch.setattr(logs_views, "_ws_may_read_audit", may_read_audit)
    monkeypatch.setattr(logs_views, "_enforce_query_allowlist", lambda _query: None)
    monkeypatch.setattr(logs_views, "_ws_recheck", recheck)
    monkeypatch.setattr(logs_views.websockets, "connect", connect)
    browser = _Browser()

    await logs_views.tail_logs(browser, query='{job="node-agent"}')  # type: ignore[arg-type]

    assert opened["additional_headers"] == {"Authorization": f"Bearer {TOKEN}"}
    assert opened["url"].startswith("ws://faden-loki:3100/loki/api/v1/tail?")
    assert browser.sent == ['{"streams": []}']


@pytest.mark.anyio()
async def test_a_machine_s_push_reaches_loki_with_the_token(
    fastapi_app: FastAPI, client: AsyncClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    forwarded: list[httpx.Request] = []

    def loki(request: httpx.Request) -> httpx.Response:
        forwarded.append(request)
        return httpx.Response(204)

    monkeypatch.setattr(settings, "loki_token", TOKEN)
    monkeypatch.setattr(settings, "loki_base_url", "http://faden-loki:3100")
    monkeypatch.setattr(node_views, "_loki_http", httpx.AsyncClient(transport=httpx.MockTransport(loki)))
    fastapi_app.dependency_overrides[node_views._push_sender] = lambda: "192.0.2.49"
    push = {"streams": [{"stream": {"job": "node-agent"}, "values": [["1", "hello"]]}]}
    try:
        response = await client.post("/api/node-files/logs/loki/api/v1/push", json=push)
    finally:
        fastapi_app.dependency_overrides.pop(node_views._push_sender, None)
        monkeypatch.setattr(node_views, "_loki_http", None)
    assert response.status_code == 204
    assert forwarded[0].headers["Authorization"] == f"Bearer {TOKEN}"
    assert forwarded[0].headers["Content-Type"] == "application/json"
    assert json.loads(forwarded[0].content)["streams"][0]["stream"]["host"] == "192.0.2.49"


@pytest.mark.anyio()
async def test_behind_the_gate_a_machine_gets_no_straight_address(
    fastapi_app: FastAPI, client: AsyncClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only the server holds the token: a straight address would answer 401 to every push."""
    monkeypatch.setattr(settings, "loki_token", TOKEN)
    monkeypatch.setattr(settings, "loki_base_url", "http://faden-loki:3100")
    monkeypatch.setattr(settings, "agent_loki_url", "")
    fastapi_app.dependency_overrides[node_views._authenticate_node] = lambda: SimpleNamespace(id="n1")
    try:
        asked = await client.get("/api/node-files/log-sink", params={"via": "backend"})
        older = await client.get("/api/node-files/log-sink", headers={"host": "192.0.2.61"})
        monkeypatch.setattr(settings, "agent_loki_url", "https://logs.example.org")
        own = await client.get("/api/node-files/log-sink", headers={"host": "192.0.2.61"})
    finally:
        fastapi_app.dependency_overrides.pop(node_views._authenticate_node, None)
    assert asked.json() == {"loki_url": "/api/node-files/logs", "via": "backend"}
    assert older.json() == {"loki_url": None}
    assert own.json() == {"loki_url": "https://logs.example.org"}, "an address the operator set is theirs"


def test_the_live_tail_handshake_never_reaches_the_log_at_debug() -> None:
    """At DEBUG, websockets logs a handshake's headers, the gate's "Authorization: Bearer" among them."""
    import logging

    from faden_backend.log import quiet_handshake_loggers

    logger = logging.getLogger("websockets.client")
    before = logging.getLogger("websockets").level
    try:
        logging.getLogger("websockets").setLevel(logging.DEBUG)
        quiet_handshake_loggers()
        assert not logger.isEnabledFor(logging.DEBUG)
        assert logger.isEnabledFor(logging.INFO)
    finally:
        logging.getLogger("websockets").setLevel(before)


def test_a_served_handshake_leaves_its_headers_out_of_the_log() -> None:
    """The server side logs the headers to "uvicorn.error", the logger uvicorn hands websockets."""
    import logging

    from faden_backend.log import quiet_handshake_loggers

    served = logging.getLogger("uvicorn.error")
    seen: list[str] = []

    class Keep(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            seen.append(record.getMessage())

    keep, before = Keep(), served.level
    served.addHandler(keep)
    served.setLevel(logging.DEBUG)
    try:
        quiet_handshake_loggers()
        quiet_handshake_loggers()  # once is enough, however often the app is built
        served.debug("< GET %s HTTP/1.1", "/ws?token=abc")
        served.debug("< %s: %s", "Cookie", "fapiauth=secret")
        served.debug("> %s: %s", "Set-Cookie", "fapiauth=secret")
        served.debug("< %s %s %s", "GET", "/ws?token=abc", "HTTP/1.1")  # how the Sans-I/O server may put it
        served.debug("< %s", "TEXT '{\"cookie\": \"secret\"}' [22 bytes]")  # a frame's preview
        served.debug("> EOF")
        served.debug("! invalid handshake")
        logging.LoggerAdapter(served, {"websocket": object()}).debug("%s", "a legacy connection's line")
        served.debug("connection open")
        served.info("< %s: %s", "an info line", "stays")
    finally:
        served.removeHandler(keep)
        served.setLevel(before)
    assert seen == ["connection open", "< an info line: stays"]
    assert sum(type(item).__name__ == "_DropHandshakeLines" for item in served.filters) == 1
