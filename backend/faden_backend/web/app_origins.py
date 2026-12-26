"""Apps on other websites: the origins an administrator allows, and the CORS answers on the app routes.

An app that runs in a page of another site (a private Nextcloud, for example) calls this server from that
page. The browser lets it read the answers only when the server names the page's origin in
``Access-Control-Allow-Origin``. The administrator lists these origins in the setting ``api.app_origins``
(console: Admin > Security; ``faden app-origins``): exact origins only, nothing that matches more than one site
(ASVS 5.0 V3.4.2).

Only the routes an app needs answer cross-site (``APP_ROUTES``): health, the password sign-in and the app
sign-ins (agent tokens, pairing). Apps send their token in ``Authorization`` and no cookie, so
``Access-Control-Allow-Credentials`` is never sent: a listed origin still cannot use a console session's
cookie.
The console, the admin API and the cookie routes never answer cross-site. The gateway answers its agent routes
the same way (``faden_gateway.web.middleware.app_origins``).
"""

from __future__ import annotations

import ipaddress
import re
from collections.abc import Awaitable, Callable, Iterable
from functools import lru_cache
from urllib.parse import urlsplit

from starlette.types import ASGIApp, Message, Receive, Scope, Send

#: The setting that lists the origins, comma-separated.
SETTING_KEY = "api.app_origins"
#: At most this many origins.
MAX_ORIGINS = 50
_MAX_ORIGIN_LEN = 255
#: Plain HTTP only for the machine itself (an app in development).
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "[::1]"})
_DEFAULT_PORTS = {"https": 443, "http": 80}
_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_HOST_NAME = re.compile(rf"(?=.{{1,253}}$){_LABEL}(?:\.{_LABEL})*")

#: The backend routes an app calls from a page of another site.
APP_ROUTES = frozenset({
    "/api/health",
    "/api/auth/jwt/login",
    "/api/agent-tokens",
    "/api/agent-tokens/refresh",
    "/api/agent-tokens/revoke",
    "/api/agent-tokens/pairings",
    "/api/agent-tokens/pairings/token",
})

ALLOW_METHODS = "GET, POST, PUT, PATCH, DELETE, OPTIONS"
_ALLOWED_METHODS = frozenset(m.strip() for m in ALLOW_METHODS.split(","))
ALLOW_HEADERS = (
    "Authorization, Content-Type, X-Faden-Tool-Mode, X-Faden-Events, X-Faden-Conversation-Id, X-Faden-Turn-Id"
)
#: How long a browser keeps a preflight's answer, in seconds: a removed origin stops working within this time.
MAX_AGE_S = 600


def canonical_origin(raw: str) -> str:  # noqa: C901
    """*raw* as the origin a browser sends (``https://cloud.example.org``); ``ValueError`` when it is not one.

    Lower-case scheme and host, no default port, no trailing slash. Refused: anything but https (http only for
    localhost, 127.0.0.1 and [::1]), a wildcard, a path, a query, a fragment, a user name or password.
    """
    text = raw.strip()
    if not text or len(text) > _MAX_ORIGIN_LEN or "*" in text:
        msg = f"Not an exact origin: {raw!r}."
        raise ValueError(msg)
    if text.endswith("/"):
        text = text[:-1]
    try:
        parts = urlsplit(text)
        port = parts.port
    except ValueError as exc:
        msg = f"Not an exact origin: {raw!r}."
        raise ValueError(msg) from exc
    scheme = parts.scheme.lower()
    if scheme not in _DEFAULT_PORTS or parts.path or parts.query or parts.fragment or "@" in parts.netloc:
        msg = f"Not an exact origin (scheme://host[:port], nothing after it): {raw!r}."
        raise ValueError(msg)
    host = (parts.hostname or "").lower()
    if not host:
        msg = f"Not an exact origin: {raw!r}."
        raise ValueError(msg)
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        if not _HOST_NAME.fullmatch(host):
            msg = f"Not a host name: {host!r}."
            raise ValueError(msg) from None
        shown = host
    else:
        shown = f"[{address.compressed}]" if address.version == 6 else address.compressed
    if scheme == "http" and shown not in _LOOPBACK_HOSTS:
        msg = f"Plain http only for localhost, 127.0.0.1 and [::1]: {raw!r}. Use https."
        raise ValueError(msg)
    if port is not None and port != _DEFAULT_PORTS[scheme]:
        return f"{scheme}://{shown}:{port}"
    return f"{scheme}://{shown}"


def split_origins(value: object) -> list[str]:
    """The origins of the setting's value, as stored (comma-separated)."""
    return [p.strip() for p in str(value or "").split(",") if p.strip()]


def check_app_origins(value: object) -> None:
    """Refuse a value that is not a list of exact origins, each written as a browser sends it, at most 50."""
    origins = split_origins(value)
    if len(origins) > MAX_ORIGINS:
        msg = f"At most {MAX_ORIGINS} origins."
        raise ValueError(msg)
    for origin in origins:
        if canonical_origin(origin) != origin:
            msg = f"Write the origin as {canonical_origin(origin)!r}, not {origin!r}."
            raise ValueError(msg)
    if len(set(origins)) != len(origins):
        msg = "An origin is listed twice."
        raise ValueError(msg)


class _Origins:
    """The stored list as this process last loaded it (``runtime_sync``). Never read from the environment:
    when an administrator empties the list, nothing is allowed."""

    value: str = ""


ORIGINS = _Origins()


@lru_cache(maxsize=8)
def allowed_set(value: str) -> frozenset[str]:
    """The setting's value as a set, for a lookup per request."""
    return frozenset(split_origins(value))


def _header(scope: Scope, name: bytes) -> str | None:
    for key, value in scope.get("headers") or ():
        if key == name:
            return value.decode("latin-1")
    return None


class AppOriginsCors:
    """Answer CORS on *routes* for the origins *allowed* returns; every other request passes untouched.

    A preflight from a listed origin is answered here (204); one from any other origin gets 403 and no CORS
    header. Other requests go on, and a listed origin is named on the answer, streamed answers included.
    ``Vary: Origin`` goes on every answer of these routes that a page of another site asked for.
    """

    def __init__(
        self,
        app: ASGIApp,
        *,
        routes: Iterable[str] = APP_ROUTES,
        prefixes: Iterable[str] = (),
        allowed: Callable[[], Awaitable[frozenset[str]]],
    ) -> None:
        self.app = app
        self.routes = frozenset(routes)
        self.prefixes = tuple(prefixes)
        self.allowed = allowed

    def _covers(self, path: str) -> bool:
        return path in self.routes or (bool(self.prefixes) and path.startswith(self.prefixes))

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Answer a preflight here; name a listed origin on the answer of any other request."""
        if scope["type"] != "http" or not self._covers(scope.get("path", "")):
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


async def backend_allowed() -> frozenset[str]:
    """The listed origins as this process knows them, brought up to date with the database first."""
    from faden_backend.services.system_settings.runtime_sync import current  # noqa: PLC0415

    await current()
    return allowed_set(str(ORIGINS.value or ""))
