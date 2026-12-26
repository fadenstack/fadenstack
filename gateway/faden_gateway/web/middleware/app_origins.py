"""Apps on other websites: CORS answers on the agent routes, for the origins an administrator allows.

The backend keeps the list (setting ``api.app_origins``, exact origins checked when they are saved: the
backend's ``faden_backend/web/app_origins.py``). The gateway reads it from the backend database and reads it
again after ``REFRESH_S`` seconds, so a change made in the console or with ``faden app-origins`` applies here
within that time.

Only ``/v1/agents/<agent>/...`` answers cross-site: the routes an app's agent uses, signed in by its token in
``Authorization``. ``Access-Control-Allow-Credentials`` is never sent (ASVS 5.0 V3.4.2).
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Iterable
from typing import Any

from starlette.types import ASGIApp, Message, Receive, Scope, Send

SETTING_KEY = "api.app_origins"
#: The gateway's routes an app calls from a page of another site.
APP_PREFIXES = ("/v1/agents/",)
ALLOW_METHODS = "GET, POST, PUT, PATCH, DELETE, OPTIONS"
_ALLOWED_METHODS = frozenset(m.strip() for m in ALLOW_METHODS.split(","))
ALLOW_HEADERS = (
    "Authorization, Content-Type, X-Faden-Tool-Mode, X-Faden-Events, X-Faden-Conversation-Id, X-Faden-Turn-Id"
)
MAX_AGE_S = 600
#: How long the list read from the backend database is used before it is read again.
REFRESH_S = 10.0


def _header(scope: Scope, name: bytes) -> str | None:
    for key, value in scope.get("headers") or ():
        if key == name:
            return value.decode("latin-1")
    return None


def parse(value: object) -> frozenset[str]:
    """The stored value (``{"value": "a,b"}`` or ``"a,b"``) as a set of origins."""
    if isinstance(value, dict):
        value = value.get("value", "")
    return frozenset(p.strip() for p in str(value or "").split(",") if p.strip())


class StoredOrigins:
    """The listed origins, read from the backend database at most every ``REFRESH_S`` seconds.

    When the database cannot be read, the last list read stays in use (none before the first read).
    """

    def __init__(self, read: Callable[[list[str]], Awaitable[list[Any] | None]] | None = None) -> None:
        self._read = read
        self._origins: frozenset[str] = frozenset()
        self._read_at = float("-inf")
        self._lock = asyncio.Lock()

    async def __call__(self) -> frozenset[str]:
        if time.monotonic() - self._read_at < REFRESH_S:
            return self._origins
        async with self._lock:
            if time.monotonic() - self._read_at < REFRESH_S:
                return self._origins
            read = self._read
            if read is None:
                from faden_gateway.services.gateway.settings_loader import _read as read  # noqa: PLC0415
            rows = await read([SETTING_KEY])
            self._read_at = time.monotonic()
            if rows is not None:
                found = [row["value_json"] for row in rows if row["key"] == SETTING_KEY]
                self._origins = parse(_json(found[0])) if found else frozenset()
            return self._origins


def _json(raw: Any) -> Any:
    if isinstance(raw, str):
        import json  # noqa: PLC0415

        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return raw
    return raw


class AppOriginsCors:
    """Answer CORS on the *prefixes* for the origins *allowed* returns; every other request passes untouched.

    A preflight from a listed origin is answered here (204); one from any other origin gets 403 and no CORS
    header. Other requests go on, and a listed origin is named on the answer, streamed answers included.
    """

    def __init__(
        self,
        app: ASGIApp,
        *,
        prefixes: Iterable[str] = APP_PREFIXES,
        allowed: Callable[[], Awaitable[frozenset[str]]],
    ) -> None:
        self.app = app
        self.prefixes = tuple(prefixes)
        self.allowed = allowed

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not str(scope.get("path", "")).startswith(self.prefixes):
            await self.app(scope, receive, send)
            return
        origin = _header(scope, b"origin")
        if origin is None:
            await self.app(scope, receive, send)
            return
        listed = origin in await self.allowed()
        asked = _header(scope, b"access-control-request-method")
        if scope["method"] == "OPTIONS" and asked is not None:
            method_ok = asked.strip().upper() in _ALLOWED_METHODS
            await self._preflight(send, origin if listed and method_ok else None)
            return

        async def send_with_cors(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = [
                    (k, v) for k, v in message.get("headers", [])
                    if k.lower() not in {b"access-control-allow-origin", b"access-control-allow-credentials"}
                ]
                headers.append((b"vary", b"Origin"))
                if listed:
                    headers.append((b"access-control-allow-origin", origin.encode("latin-1")))
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_with_cors)

    @staticmethod
    async def _preflight(send: Send, origin: str | None) -> None:
        headers = [(b"vary", b"Origin, Access-Control-Request-Method, Access-Control-Request-Headers")]
        if origin is not None:
            headers += [
                (b"access-control-allow-origin", origin.encode("latin-1")),
                (b"access-control-allow-methods", ALLOW_METHODS.encode()),
                (b"access-control-allow-headers", ALLOW_HEADERS.encode()),
                (b"access-control-max-age", str(MAX_AGE_S).encode()),
            ]
        headers.append((b"content-length", b"0"))
        status = 204 if origin is not None else 403
        await send({"type": "http.response.start", "status": status, "headers": headers})
        await send({"type": "http.response.body", "body": b""})
