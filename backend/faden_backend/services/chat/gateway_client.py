"""Async HTTP client for proxying chat requests to the API gateway.

The backend uses cookie-based auth (``fapiauth`` httponly JWT).  This
client converts that to a ``Bearer`` token that the gateway expects and
proxies all chat-related requests, including SSE streams.

Usage::

    client = GatewayChatClient()
    models = await client.list_models(jwt="<token>")
    stream = await client.open_stream_chat(payload, jwt="<token>")
    async for chunk in stream.body:
        ...  # forward SSE bytes (and stream.headers)
"""

from __future__ import annotations

import logging
import json
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import httpx
import jwt as pyjwt

from faden_backend.settings import settings
from faden_backend.services.tls import default_httpx_verify

logger = logging.getLogger(__name__)

_CONNECT_TIMEOUT = 10.0
_READ_TIMEOUT = 300.0  # 5 min for long generation

#: Gateway response headers the browser needs from a streamed completion: the
#: trace id a reply's info button opens the debug panel with, and the reply's
#: row in the chat (its turn), which the page tries again.
FORWARDED_STREAM_HEADERS = ("x-langfuse-trace-id", "x-faden-turn-id")
#: The chat page reads the gateway's events, of a reply and of one tried again: a tool that waits for the
#: user's approval, one the chat's tool mode refused.
_EVENTS = {"X-Faden-Events": "ag-ui"}

#: The header that carries a caller's right to weaken a chat's PII policy below
#: the tenant's (``pii.session:weaken``, or a superuser). Its value is a grant
#: only the backend can sign -- a short JWT with the users' secret, for one user
#: and one chat -- so a caller who reaches the gateway directly cannot claim the
#: right. The gateway stores it with the chat's override.
PII_WEAKEN_HEADER = "X-PII-Allow-Weaken"
#: The ``typ`` of the grant; the gateway accepts no other token in that header.
PII_WEAKEN_TOKEN_TYPE = "pii_weaken"  # noqa: S105 - a claim value, not a secret
PII_WEAKEN_TTL_SEC = 60


def pii_weaken_grant(user_id: str, session_id: str | None, *, secret: str) -> str:
    """The signed grant that *user_id* may weaken the PII policy of *session_id* ("" before a chat exists)."""
    now = int(time.time())
    claims = {
        "typ": PII_WEAKEN_TOKEN_TYPE,
        "sub": user_id,
        "sid": session_id or "",
        "jti": uuid.uuid4().hex,
        "iat": now,
        "exp": now + PII_WEAKEN_TTL_SEC,
    }
    return pyjwt.encode(claims, secret, algorithm="HS256")


#: The grant for the gateway's erase (an administrator's delete, an account deleted): only the backend signs it.
ERASE_GRANT_HEADER = "X-Faden-Erase-Grant"
ERASE_TOKEN_TYPE = "chat_erase"  # noqa: S105 - a claim value, not a secret
ERASE_TTL_SEC = 60


def erase_grant(scope: str, target: str, *, secret: str) -> str:
    """The signed grant that the gateway may erase *target* (a chat, project, file id, or a user id)."""
    now = int(time.time())
    claims = {
        "typ": ERASE_TOKEN_TYPE, "scope": scope, "target": target, "jti": uuid.uuid4().hex,
        "iat": now, "exp": now + ERASE_TTL_SEC,
    }
    return pyjwt.encode(claims, secret, algorithm="HS256")


#: The grant for reading a grant's evidence in the gateway, which alone decrypts it: only the backend signs it,
#: for one grant and part, or one search by place.
EVIDENCE_GRANT_HEADER = "X-Faden-Evidence-Grant"
EVIDENCE_TOKEN_TYPE = "grant_evidence"  # noqa: S105 - a claim value, not a secret
EVIDENCE_TTL_SEC = 60


def evidence_grant(what: dict[str, Any], *, reader: str, tenant_id: str, secret: str) -> str:
    """The signed grant that the gateway may decrypt *what* (``grant`` + ``part``, or ``place`` + window) for
    *reader*."""
    now = int(time.time())
    claims = {
        **what, "typ": EVIDENCE_TOKEN_TYPE, "sub": reader, "tenant": tenant_id, "jti": uuid.uuid4().hex,
        "iat": now, "exp": now + EVIDENCE_TTL_SEC,
    }
    return pyjwt.encode(claims, secret, algorithm="HS256")


#: The grant for ending an agent's running grants in the gateway (the agent turned off, or on again): only the
#: backend signs it, for one agent.
AGENT_SWITCH_HEADER = "X-Faden-Agent-Switch"
AGENT_SWITCH_TOKEN_TYPE = "agent_switch"  # noqa: S105 - a claim value, not a secret
AGENT_SWITCH_TTL_SEC = 60


def agent_switch_grant(agent_id: str, *, secret: str) -> str:
    """The signed grant that the gateway may end the running grants of *agent_id*."""
    now = int(time.time())
    claims = {
        "typ": AGENT_SWITCH_TOKEN_TYPE, "agent": agent_id, "jti": uuid.uuid4().hex,
        "iat": now, "exp": now + AGENT_SWITCH_TTL_SEC,
    }
    return pyjwt.encode(claims, secret, algorithm="HS256")


class GrantsEndFailed(RuntimeError):
    """The gateway did not end an agent's grants (not reached, or refused)."""


class EvidenceUnavailable(RuntimeError):
    """The gateway did not hand over a grant's evidence (not reached, refused, not found)."""

    def __init__(self, message: str, status_code: int = 502) -> None:
        super().__init__(message)
        self.status_code = status_code


class EraseFailed(RuntimeError):
    """The gateway did not erase what it was asked to (not reached, refused, not found)."""

    def __init__(self, message: str, status_code: int = 502) -> None:
        super().__init__(message)
        self.status_code = status_code


async def _nothing() -> None:
    return None


@dataclass
class GatewayStream:
    """A streamed completion: headers to pass on, then the SSE bytes."""

    headers: dict[str, str]
    body: AsyncIterator[bytes]
    #: Closes the gateway response; safe to call after the body finished.
    aclose: Callable[[], Awaitable[None]] = _nothing


def _sse_error(error: dict[str, Any], faden: dict[str, Any] | None = None) -> bytes:
    body: dict[str, Any] = {"error": error}
    if faden:
        body["faden"] = faden
    return f"data: {json.dumps(body, ensure_ascii=False)}\n\n".encode()


async def _sse_events(error: dict[str, Any], faden: dict[str, Any] | None = None) -> AsyncIterator[bytes]:
    """An error event and the end of the stream, as the chat client reads them.

    *faden* is the gateway's ``faden`` object (a refused prompt's
    ``governance`` notice): it goes along, so the chat can show the notice on
    the turn and offer "edit and resend".
    """
    yield _sse_error(error, faden)
    yield b"data: [DONE]\n\n"


def _faden_of(body_bytes: bytes) -> dict[str, Any] | None:
    """The ``faden`` object of a gateway error body, if it has one."""
    try:
        detail = json.loads(body_bytes) if body_bytes else None
    except Exception:
        return None
    faden = detail.get("faden") if isinstance(detail, dict) else None
    return faden if isinstance(faden, dict) else None


def _unavailable_error() -> dict[str, Any]:
    return {
        "message": "Gateway unavailable",
        "type": "gateway_unavailable",
        "code": "gateway_unavailable",
    }


def _http_error(resp: httpx.Response, body_bytes: bytes) -> dict[str, Any]:
    """The gateway's error, as an SSE error object (its own when it sent one)."""
    body_text = body_bytes.decode("utf-8", errors="replace")
    try:
        detail = json.loads(body_text) if body_text else {}
    except Exception:
        detail = {"error": {"message": body_text or resp.reason_phrase}}
    if not isinstance(detail, dict):
        detail = {"error": {"message": str(detail)}}
    error_obj = dict(detail.get("error") if isinstance(detail.get("error"), dict) else {})
    error_obj.setdefault("message", resp.reason_phrase or "Gateway request failed")
    error_obj.setdefault("type", "gateway_error")
    error_obj.setdefault("code", "gateway_http_error")
    error_obj.setdefault("status", resp.status_code)
    return error_obj

# One client per event loop, shared by every chat request.
#
# Each request used to build its own ``httpx.AsyncClient`` and never close
# it. Building one loads the CA bundle into a fresh SSL context -- ~400 ms on
# the dev workstation, synchronously, on the event loop, even for a plain
# http:// gateway. The chat page makes eight to ten proxy calls per message,
# so every send stalled the whole backend for 3-5 s: the completion waited
# behind them, and everything else the backend serves waited too. Shared, the
# cost is paid once and connections to the gateway are kept alive.
#
# Keyed by loop because a client's connection pool belongs to the loop it was
# first used on; tests run each case on a new one.
_shared: dict[int, GatewayChatClient] = {}


def shared_client() -> GatewayChatClient:
    """The process's gateway client for the running event loop."""
    import asyncio  # noqa: PLC0415

    key = id(asyncio.get_running_loop())
    client = _shared.get(key)
    if client is None:
        client = GatewayChatClient(base_url=settings.gateway_url)
        _shared[key] = client
    return client


async def close_shared_client() -> None:
    """Close the running loop's shared client, on shutdown."""
    import asyncio  # noqa: PLC0415

    client = _shared.pop(id(asyncio.get_running_loop()), None)
    if client is not None:
        await client.close()


class GatewayChatClient:
    """Thin async proxy for the API gateway chat endpoints."""

    def __init__(self, base_url: str | None = None) -> None:
        self._base_url = (base_url or settings.gateway_url).rstrip("/")
        self._client: httpx.AsyncClient | None = None

    # -- lifecycle ----------------------------------------------------------

    def _ensure_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                verify=default_httpx_verify(),
                base_url=self._base_url,
                timeout=httpx.Timeout(
                    connect=_CONNECT_TIMEOUT,
                    read=_READ_TIMEOUT,
                    write=_READ_TIMEOUT,
                    pool=_CONNECT_TIMEOUT,
                ),
            )
        return self._client

    async def close(self) -> None:
        if self._client:
            await self._client.aclose()
            self._client = None

    # -- helpers ------------------------------------------------------------

    @staticmethod
    def _headers(jwt: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {jwt}"}

    # -- chat completions (streaming) ---------------------------------------

    async def open_stream_chat(
        self,
        payload: dict[str, Any],
        jwt: str,
    ) -> GatewayStream:
        """Start a streamed ``/v1/chat/completions`` on the gateway.

        The gateway's headers are read before its body, so the proxy can pass
        them on: a ``StreamingResponse``'s headers are fixed before its body
        starts, and the old generator only reached the gateway once they
        were. The trace id (``x-langfuse-trace-id``) never got to the browser,
        and a new reply's info button did nothing until the page was
        reloaded and the stored message brought its trace id along.

        Failures do not raise: they come back as an SSE ``error`` event the
        chat client already shows, as before.
        """
        return await self._open_stream(
            "POST", "/v1/chat/completions", jwt, json=payload, extra_headers=_EVENTS,
        )

    async def open_stream_retry(
        self, session_id: str, turn_id: str, body: dict[str, Any], jwt: str,
    ) -> GatewayStream:
        """Try a chat's last failed or stopped reply again; it streams like a completion."""
        return await self._open_stream(
            "POST", f"/v1/sessions/{session_id}/turns/{turn_id}/retry", jwt, json=body, extra_headers=_EVENTS,
        )

    async def stop_turn(self, session_id: str, turn_id: str, jwt: str) -> Any:
        """Stop a reply being written in a chat; what was written is kept."""
        client = self._ensure_client()
        resp = await client.post(
            f"/v1/sessions/{session_id}/turns/{turn_id}/stop", headers=self._headers(jwt),
        )
        resp.raise_for_status()
        return resp.json()

    async def open_stream_resume(self, session_id: str, jwt: str) -> GatewayStream:
        """Reconnect to a session's in-progress (or just finished) stream.

        Like :meth:`open_stream_chat`: the trace id comes back as a header.
        No buffered stream (the gateway's 204) is an empty body.
        """
        return await self._open_stream(
            "GET", f"/v1/sessions/{session_id}/stream", jwt,
        )

    async def _open_stream(
        self,
        method: str,
        url: str,
        jwt: str,
        extra_headers: dict[str, str] | None = None,
        **kwargs: Any,
    ) -> GatewayStream:
        client = self._ensure_client()
        try:
            request = client.build_request(
                method, url, headers={**self._headers(jwt), **(extra_headers or {})}, **kwargs,
            )
            resp = await client.send(request, stream=True)
        except Exception:
            logger.exception("Streaming chat proxy error")
            return GatewayStream({}, _sse_events(_unavailable_error()))

        if resp.is_error:
            try:
                body_bytes = await resp.aread()
            except Exception:
                body_bytes = b""
            finally:
                await resp.aclose()
            return GatewayStream({}, _sse_events(_http_error(resp, body_bytes), _faden_of(body_bytes)))

        headers = {
            name: resp.headers[name]
            for name in FORWARDED_STREAM_HEADERS
            if name in resp.headers
        }

        async def body() -> AsyncIterator[bytes]:
            try:
                async for chunk in resp.aiter_bytes():
                    yield chunk
            except Exception:
                logger.exception("Streaming chat proxy error")
                async for event in _sse_events(_unavailable_error()):
                    yield event
            finally:
                await resp.aclose()

        return GatewayStream(headers, body(), resp.aclose)

    # -- chat completions (non-streaming) -----------------------------------

    async def chat(
        self,
        payload: dict[str, Any],
        jwt: str,
    ) -> httpx.Response:
        """Non-streaming chat completions."""
        client = self._ensure_client()
        resp = await client.post(
            "/v1/chat/completions",
            json=payload,
            headers=self._headers(jwt),
        )
        return resp

    # -- stream reconnection ------------------------------------------------

    async def stream_status(self, session_id: str, jwt: str) -> Any:
        """Check if a stream is active for *session_id*."""
        client = self._ensure_client()
        resp = await client.get(
            f"/v1/sessions/{session_id}/stream/status",
            headers=self._headers(jwt),
        )
        resp.raise_for_status()
        return resp.json()

    # -- models -------------------------------------------------------------

    async def list_models(self, jwt: str) -> Any:
        client = self._ensure_client()
        resp = await client.get("/v1/models", headers=self._headers(jwt))
        resp.raise_for_status()
        return resp.json()

    # -- capacity -----------------------------------------------------------

    async def get_capacity(self, jwt: str) -> Any:
        client = self._ensure_client()
        resp = await client.get(
            "/v1/sessions/capacity", headers=self._headers(jwt),
        )
        resp.raise_for_status()
        return resp.json()

    # -- projects -----------------------------------------------------------

    async def list_projects(self, jwt: str) -> Any:
        client = self._ensure_client()
        resp = await client.get(
            "/v1/sessions/projects", headers=self._headers(jwt),
        )
        resp.raise_for_status()
        return resp.json()

    async def create_project(self, body: dict[str, Any], jwt: str) -> Any:
        client = self._ensure_client()
        resp = await client.post(
            "/v1/sessions/projects", json=body, headers=self._headers(jwt),
        )
        resp.raise_for_status()
        return resp.json()

    async def get_project(self, project_id: str, jwt: str) -> Any:
        client = self._ensure_client()
        resp = await client.get(
            f"/v1/sessions/projects/{project_id}", headers=self._headers(jwt),
        )
        resp.raise_for_status()
        return resp.json()

    async def update_project(
        self, project_id: str, body: dict[str, Any], jwt: str,
    ) -> Any:
        client = self._ensure_client()
        resp = await client.patch(
            f"/v1/sessions/projects/{project_id}",
            json=body,
            headers=self._headers(jwt),
        )
        resp.raise_for_status()
        return resp.json()

    async def delete_project(self, project_id: str, jwt: str) -> None:
        client = self._ensure_client()
        resp = await client.delete(
            f"/v1/sessions/projects/{project_id}", headers=self._headers(jwt),
        )
        resp.raise_for_status()

    # -- sessions -----------------------------------------------------------

    async def list_sessions(
        self, jwt: str, *, project_id: str | None = None,
    ) -> Any:
        client = self._ensure_client()
        params: dict[str, str] = {}
        if project_id:
            params["project_id"] = project_id
        resp = await client.get(
            "/v1/sessions", params=params, headers=self._headers(jwt),
        )
        resp.raise_for_status()
        return resp.json()

    async def create_session(self, body: dict[str, Any], jwt: str) -> Any:
        client = self._ensure_client()
        resp = await client.post(
            "/v1/sessions", json=body, headers=self._headers(jwt),
        )
        resp.raise_for_status()
        return resp.json()

    async def get_session(self, session_id: str, jwt: str) -> Any:
        client = self._ensure_client()
        resp = await client.get(
            f"/v1/sessions/{session_id}", headers=self._headers(jwt),
        )
        resp.raise_for_status()
        return resp.json()

    async def update_session(
        self, session_id: str, body: dict[str, Any], jwt: str,
    ) -> Any:
        client = self._ensure_client()
        resp = await client.patch(
            f"/v1/sessions/{session_id}",
            json=body,
            headers=self._headers(jwt),
        )
        resp.raise_for_status()
        return resp.json()

    async def erase(self, scope: str, target: str, *, secret: str) -> dict[str, int]:
        """Have the gateway erase chat data for good, files first (services/gateway/erasure.py there)."""
        client = self._ensure_client()
        try:
            response = await client.post(
                "/internal/chat-erase",
                json={"scope": scope, "target": target},
                headers={ERASE_GRANT_HEADER: erase_grant(scope, target, secret=secret)},
            )
        except httpx.HTTPError as exc:
            raise EraseFailed(f"The gateway could not be reached: {exc}") from exc
        if response.status_code != 200:  # noqa: PLR2004
            raise EraseFailed(f"The gateway answered {response.status_code}.", status_code=502)
        return response.json()

    async def grant_evidence(
        self, what: dict[str, Any], *, reader: str, tenant_id: str, secret: str,
    ) -> dict[str, Any]:
        """A grant's evidence, decrypted by the gateway (``/internal/grant-evidence`` there), for *reader*.

        Only after the caller checked that *reader* may read it, and recorded the read.
        """
        client = self._ensure_client()
        token = evidence_grant(what, reader=reader, tenant_id=tenant_id, secret=secret)
        try:
            response = await client.post("/internal/grant-evidence", headers={EVIDENCE_GRANT_HEADER: token})
        except httpx.HTTPError as exc:
            raise EvidenceUnavailable(f"The gateway could not be reached: {exc}") from exc
        if response.status_code == 404:  # noqa: PLR2004
            raise EvidenceUnavailable("The gateway has no such grant.", status_code=404)
        if response.status_code != 200:  # noqa: PLR2004
            raise EvidenceUnavailable(f"The gateway answered {response.status_code}.")
        return response.json()

    async def end_agent_grants(self, agent_id: str, *, secret: str) -> int:
        """End the running grants of *agent_id* in the gateway (``/internal/agent-grants-end``); how many."""
        client = self._ensure_client()
        token = agent_switch_grant(agent_id, secret=secret)
        try:
            response = await client.post(
                "/internal/agent-grants-end", json={"agent": agent_id}, headers={AGENT_SWITCH_HEADER: token},
            )
        except httpx.HTTPError as exc:
            raise GrantsEndFailed(f"The gateway could not be reached: {exc}") from exc
        if response.status_code != httpx.codes.OK:
            raise GrantsEndFailed(f"The gateway answered {response.status_code}.")
        return int(response.json().get("ended") or 0)

    async def delete_session(self, session_id: str, jwt: str) -> None:
        client = self._ensure_client()
        resp = await client.delete(
            f"/v1/sessions/{session_id}", headers=self._headers(jwt),
        )
        resp.raise_for_status()

    # -- messages -----------------------------------------------------------

    async def list_messages(
        self, session_id: str, jwt: str, *, limit: int = 100,
    ) -> Any:
        client = self._ensure_client()
        resp = await client.get(
            f"/v1/sessions/{session_id}/messages",
            params={"limit": limit},
            headers=self._headers(jwt),
        )
        resp.raise_for_status()
        return resp.json()

    async def get_session_summary(self, session_id: str, jwt: str) -> Any:
        """The chat's summary of its earlier messages, written by a model (0.7.2 K)."""
        client = self._ensure_client()
        resp = await client.get(f"/v1/sessions/{session_id}/summary", headers=self._headers(jwt))
        resp.raise_for_status()
        return resp.json()

    # -- attachments --------------------------------------------------------

    async def upload_attachment(
        self,
        session_id: str,
        file_bytes: bytes,
        filename: str,
        content_type: str,
        jwt: str,
    ) -> Any:
        client = self._ensure_client()
        resp = await client.post(
            f"/v1/sessions/{session_id}/attachments",
            files={"file": (filename, file_bytes, content_type)},
            headers=self._headers(jwt),
        )
        resp.raise_for_status()
        return resp.json()

    async def list_attachments(self, session_id: str, jwt: str) -> Any:
        client = self._ensure_client()
        resp = await client.get(
            f"/v1/sessions/{session_id}/attachments",
            headers=self._headers(jwt),
        )
        resp.raise_for_status()
        return resp.json()

    async def delete_attachment(self, attachment_id: str, jwt: str) -> None:
        client = self._ensure_client()
        resp = await client.delete(
            f"/v1/sessions/{attachment_id}/attachments/{attachment_id}",
            headers=self._headers(jwt),
        )
        resp.raise_for_status()

    # A project's own files: they go with every chat of the project (0.7.2 J).

    async def upload_project_attachment(
        self,
        project_id: str,
        file_bytes: bytes,
        filename: str,
        content_type: str,
        jwt: str,
    ) -> Any:
        """Add a file to the project's Files."""
        client = self._ensure_client()
        resp = await client.post(
            f"/v1/sessions/projects/{project_id}/attachments",
            files={"file": (filename, file_bytes, content_type)},
            headers=self._headers(jwt),
        )
        resp.raise_for_status()
        return resp.json()

    async def list_project_attachments(self, project_id: str, jwt: str) -> Any:
        """The project's Files."""
        client = self._ensure_client()
        resp = await client.get(
            f"/v1/sessions/projects/{project_id}/attachments",
            headers=self._headers(jwt),
        )
        resp.raise_for_status()
        return resp.json()

    async def delete_project_attachment(self, project_id: str, attachment_id: str, jwt: str) -> None:
        """Remove a file from the project's Files; the gateway erases it at once."""
        client = self._ensure_client()
        resp = await client.delete(
            f"/v1/sessions/projects/{project_id}/attachments/{attachment_id}",
            headers=self._headers(jwt),
        )
        resp.raise_for_status()

    # -- tool availability / policy -----------------------------------------

    async def get_tool_catalog(
        self,
        jwt: str,
        *,
        execution_mode: str = "server_only",
    ) -> Any:
        """Fetch the global tool catalog (no session required)."""
        client = self._ensure_client()
        resp = await client.get(
            "/v1/tools/catalog",
            params={"execution_mode": execution_mode},
            headers=self._headers(jwt),
        )
        resp.raise_for_status()
        return resp.json()

    async def get_available_tools(
        self,
        session_id: str,
        jwt: str,
        *,
        include_disabled: bool = True,
        include_unavailable: bool = True,
    ) -> Any:
        client = self._ensure_client()
        resp = await client.get(
            "/v1/tools/available",
            params={
                "session_id": session_id,
                "include_disabled": str(include_disabled).lower(),
                "include_unavailable": str(include_unavailable).lower(),
            },
            headers=self._headers(jwt),
        )
        resp.raise_for_status()
        return resp.json()

    async def get_session_tool_policy(
        self, session_id: str, jwt: str,
    ) -> Any:
        client = self._ensure_client()
        resp = await client.get(
            f"/v1/sessions/{session_id}/tool-policy",
            headers=self._headers(jwt),
        )
        resp.raise_for_status()
        return resp.json()

    async def patch_session_tool_policy(
        self, session_id: str, body: dict[str, Any], jwt: str,
    ) -> Any:
        client = self._ensure_client()
        resp = await client.patch(
            f"/v1/sessions/{session_id}/tool-policy",
            json=body,
            headers=self._headers(jwt),
        )
        resp.raise_for_status()
        return resp.json()

    async def answer_approval(self, approval_id: str, approved: bool, jwt: str) -> Any:
        """Approve or decline a tool call waiting in one of the user's chats."""
        client = self._ensure_client()
        resp = await client.post(
            f"/v1/approvals/{approval_id}", json={"approved": approved}, headers=self._headers(jwt),
        )
        resp.raise_for_status()
        return resp.json()

    @staticmethod
    def _pii_headers(jwt: str, weaken_grant: str | None) -> dict[str, str]:
        headers = GatewayChatClient._headers(jwt)
        if weaken_grant:
            headers[PII_WEAKEN_HEADER] = weaken_grant
        return headers

    async def get_pii_defaults(self, jwt: str, *, weaken_grant: str | None = None) -> Any:
        client = self._ensure_client()
        resp = await client.get(
            "/v1/pii-defaults",
            headers=self._pii_headers(jwt, weaken_grant),
        )
        resp.raise_for_status()
        return resp.json()

    async def get_session_pii_policy(
        self, session_id: str, jwt: str, *, weaken_grant: str | None = None,
    ) -> Any:
        client = self._ensure_client()
        resp = await client.get(
            f"/v1/sessions/{session_id}/pii-policy",
            headers=self._pii_headers(jwt, weaken_grant),
        )
        resp.raise_for_status()
        return resp.json()

    async def patch_session_pii_policy(
        self, session_id: str, body: dict[str, Any], jwt: str,
        *, weaken_grant: str | None = None,
    ) -> Any:
        """Save the chat's override; *weaken_grant* (``pii_weaken_grant``) is stored with it as the weaken right."""
        client = self._ensure_client()
        resp = await client.patch(
            f"/v1/sessions/{session_id}/pii-policy",
            json=body,
            headers=self._pii_headers(jwt, weaken_grant),
        )
        resp.raise_for_status()
        return resp.json()

    async def delete_session_pii_policy(
        self, session_id: str, jwt: str,
    ) -> Any:
        client = self._ensure_client()
        resp = await client.delete(
            f"/v1/sessions/{session_id}/pii-policy",
            headers=self._headers(jwt),
        )
        resp.raise_for_status()
        if resp.status_code == 204:
            return None
        return resp.json()
