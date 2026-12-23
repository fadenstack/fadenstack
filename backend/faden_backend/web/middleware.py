"""What the backend does to every response, whatever route made it."""

from __future__ import annotations

from typing import Any

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from faden_backend.services.llm import runtime_network
from faden_backend.web.origin import SIGN_IN_COOKIE

#: The sign-in cookie's name in a browser that reached the console over HTTPS.
HOST_SIGN_IN_COOKIE = f"__Host-{SIGN_IN_COOKIE}"
_PLAIN = SIGN_IN_COOKIE.encode()
_HOST = HOST_SIGN_IN_COOKIE.encode()
#: Takes a sign-in cookie of the plain name out of a browser that reached the console over HTTPS.
_EXPIRE_PLAIN = _PLAIN + b'=""; Max-Age=0; Path=/; Secure; HttpOnly; SameSite=lax'


class RuntimesNetworkMiddleware:
    """Over the runtimes network the backend answers only what the gateway asks for there.

    A model runtime's container shares that network with the gateway, the backend and its worker
    (``services/llm/runtime_network.py``), and reaches the backend there without nginx: without its limits on
    sign-in, its check before the API docs, and the headers it sets. The gateway's knowledge-base calls, each
    with a person's token, are answered; every other request that came over the network gets 404, websockets
    a close (ASVS 5.0 V6.3.1, V13.4.5).

    Until Docker has named the network's subnets, the routing table decides, closed
    (``runtime_network.over_network``). Only where the backend cannot tell at all (no address, a link-local
    one, no table to read) does the request go on; the pairing routes still count it as through a proxy
    (``agents/views.py``). Outermost, also after the start-up's own middleware (``web/lifespan.py``).
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Hand the request on, or answer it here when it came over the network for another route."""
        if scope["type"] not in ("http", "websocket") or not runtime_network.network():
            await self.app(scope, receive, send)
            return
        app = scope.get("app")
        runtime_network.load_subnets_soon(getattr(getattr(app, "state", None), "docker", None))
        server = scope.get("server")
        if runtime_network.over_network(str(server[0]) if server else None) is not True or (
            scope["type"] == "http" and runtime_network.reachable_over_network(scope["method"], scope["path"])
        ):
            await self.app(scope, receive, send)
            return
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        await send({
            "type": "http.response.start", "status": 404,
            "headers": [(b"content-type", b"application/json"), (b"content-length", b"22")],
        })
        await send({"type": "http.response.body", "body": b'{"detail":"Not Found"}'})


def keep_runtimes_network_outermost(user_middleware: list[Any]) -> None:
    """Put :class:`RuntimesNetworkMiddleware` first in *user_middleware* (``app.user_middleware``): outermost.

    The start-up adds middleware of its own (metrics, tracing, plugins) in front of the factory's.
    """
    guards = [m for m in user_middleware if m.cls is RuntimesNetworkMiddleware]
    user_middleware[:] = guards + [m for m in user_middleware if m.cls is not RuntimesNetworkMiddleware]


class SecureCookiesMiddleware:
    """Mark every cookie ``Secure`` when the request arrived over HTTPS.

    The ``cookie_secure`` setting is static, and neither value suits an
    install that can switch HTTPS on and off: ``True`` breaks login over
    plain HTTP (browsers drop Secure cookies there), ``False`` leaves the
    session cookie unprotected once TLS is on. The scheme of the request
    is the fact that matters, and behind nginx it is known: uvicorn trusts
    ``X-Forwarded-Proto`` from the compose network (``FORWARDED_ALLOW_IPS``
    in docker-compose.yaml). So the flag follows the scheme: an HTTPS
    request gets Secure cookies whatever the setting says, an HTTP request
    keeps the setting's value.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope.get("scheme") != "https":
            await self.app(scope, receive, send)
            return

        async def send_secured(message: Message) -> None:
            if message["type"] == "http.response.start":
                message["headers"] = [
                    (name, secured(value)) if name.lower() == b"set-cookie" else (name, value)
                    for name, value in message.get("headers", [])
                ]
            await send(message)

        await self.app(scope, receive, send_secured)


def secured(cookie: bytes) -> bytes:
    """*cookie* (a ``Set-Cookie`` value) carrying the Secure attribute, once."""
    attributes = {part.strip().lower() for part in cookie.split(b";")}
    return cookie if b"secure" in attributes else cookie + b"; Secure"


class HostPrefixedSignInMiddleware:
    """Over HTTPS the sign-in cookie is ``__Host-fapiauth`` (ASVS 5.0 V3.3.1).

    A browser keeps a ``__Host-`` cookie only when it is Secure, has ``Path=/``
    and names no ``Domain``, and no other site or subdomain can set it. So no
    page of a neighbouring host can plant a sign-in of its choosing.

    Over HTTPS (``https`` or ``wss``, as ``SecureCookiesMiddleware`` decides):

    - a ``Set-Cookie`` of the sign-in cookie is renamed, and marked Secure;
    - in the request, ``__Host-fapiauth`` is handed on as ``fapiauth``, so the
      routes and the other middleware read one name. A ``fapiauth`` the browser
      sends is dropped, and the answer takes it out of the browser.

    Over plain HTTP nothing changes: browsers keep no ``__Host-`` cookie there.
    This runs outside the CSRF check, which must see the cookie by its name.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket") or scope.get("scheme") not in ("https", "wss"):
            await self.app(scope, receive, send)
            return
        headers, had_plain = _handed_on(scope.get("headers") or [])
        scope = {**scope, "headers": headers}
        if scope["type"] == "websocket":
            await self.app(scope, receive, send)
            return

        async def send_prefixed(message: Message) -> None:
            if message["type"] == "http.response.start":
                renamed = [
                    (name, _prefixed(value)) if name.lower() == b"set-cookie" else (name, value)
                    for name, value in message.get("headers", [])
                ]
                if had_plain:
                    renamed.append((b"set-cookie", _EXPIRE_PLAIN))
                message["headers"] = renamed
            await send(message)

        await self.app(scope, receive, send_prefixed)


def _handed_on(headers: list[tuple[bytes, bytes]]) -> tuple[list[tuple[bytes, bytes]], bool]:
    """*headers* with ``__Host-fapiauth`` as ``fapiauth`` and no other ``fapiauth``; whether one was sent.

    A name is read as the readers read it (Starlette's ``cookie_parser``: the header as latin-1, the name
    split at the first ``=`` and ``str.strip``-ed), so no padding around a name gets one past this.
    """
    out: list[tuple[bytes, bytes]] = []
    had_plain = False
    for name, value in headers:
        if name.lower() != b"cookie":
            out.append((name, value))
            continue
        kept: list[bytes] = []
        for raw in value.split(b";"):
            chunk = raw.decode("latin-1")
            key, has_value, rest = chunk.partition("=")
            key = key.strip() if has_value else ""
            if key == SIGN_IN_COOKIE:
                had_plain = True
            elif key == HOST_SIGN_IN_COOKIE:
                kept.append(_PLAIN + b"=" + rest.strip().encode("latin-1"))
            elif chunk.strip():
                kept.append(raw.strip())
        if kept:
            out.append((name, b"; ".join(kept)))
    return out, had_plain


def _prefixed(cookie: bytes) -> bytes:
    """*cookie* (a ``Set-Cookie`` value) under the ``__Host-`` name when it is the sign-in cookie."""
    key = cookie.split(b"=", 1)[0].strip()
    attributes = [part.strip().lower() for part in cookie.split(b";")[1:]]
    if key != _PLAIN or b"path=/" not in attributes or any(a.startswith(b"domain=") for a in attributes):
        return cookie
    return secured(_HOST + cookie[len(key):].lstrip())
