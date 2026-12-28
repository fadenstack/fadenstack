"""Loki-backed logs endpoints proxied via backend."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import uuid
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from urllib.parse import quote, urlencode, urlparse, urlunparse

import httpx
import websockets
from fastapi import APIRouter, Depends, HTTPException, Query, Request, WebSocket
from starlette import status
from starlette.websockets import WebSocketDisconnect

from faden_backend.db.dao.rbac_dao import RbacDAO
from faden_backend.db.models.users import User
from faden_backend.settings import settings
from faden_backend.web.api.console_sign_in import (
    MAX_UNCHECKED,
    UNCHECKED_ERRORS,
    SignInRefusedError,
    verify_sign_in,
)
from faden_backend.web.api.rbac import require_permission
from faden_backend.web.origin import origin_is_this_site

router = APIRouter()
log = logging.getLogger(__name__)

_RATE_LIMIT_PER_MINUTE = 120


#: How often an open tail checks its caller again: sign-in valid, person active, ``logs:read`` held.
RECHECK_SEC = 60.0
_WS_LOGS_PERMISSION = ("logs", "read")

#: Each audit event is also written to the log as one line, ``AUDIT {...}`` (``services/audit/chain.py``,
#: ``_copy``), with the person's e-mail and IP address. ``logs:read`` alone does not show those lines: they
#: are for those who may read the audit log (``audit:read``; ASVS 5.0 V8.2.2, GDPR Art. 5(1)(c), 25(2)).
_AUDIT_READ = ("audit", "read")
AUDIT_LINE_MARK = "AUDIT {"
#: Alloy puts the backend's audit lines in a stream of their own, with this label
#: (``shared/alloy/config.alloy``, ``loki.process "audit_stream"``). A query for someone without
#: ``audit:read`` leaves that stream out by its label, inside each stream selector; an answer drops it whole.
AUDIT_STREAM_LABEL = ("log_stream", "audit")
_AUDIT_STREAM_MATCHER = f'{AUDIT_STREAM_LABEL[0]}!="{AUDIT_STREAM_LABEL[1]}"'
#: And a line filter right after each stream selector: for lines stored before Alloy labelled them, and for a
#: stream the label missed.
_AUDIT_LINE_FILTER = f' != "{AUDIT_LINE_MARK}"'


class _WsRefusedError(Exception):
    """A tail connection that may not be served; *code* is the WebSocket close code."""

    def __init__(self, code: int, reason: str) -> None:
        self.code = code
        self.reason = reason
        super().__init__(reason)


def _ws_origin_allowed(websocket: WebSocket) -> bool:
    """Whether the handshake comes from this site: a browser always sends ``Origin`` on a WebSocket.

    Another site's page can open a socket to us with the visitor's cookie; its Origin gives it away. The
    Origin must name the host the request came to (nginx passes ``Host`` on) or, behind a dev proxy that
    rewrites ``Host``, the one it forwarded. A client that sends no Origin is no browser page, so the cookie
    check below is all it needs.
    """
    origin = websocket.headers.get("origin")
    if origin is None:
        return True
    return origin_is_this_site(origin, websocket.headers)


async def _ws_verify(websocket: WebSocket, token: str | None) -> User:
    """The user behind a console sign-in cookie who may read logs; ``_WsRefusedError`` when anything fails.

    fastapi-users' ``current_user`` dependency doesn't work on WebSocket endpoints because its transport
    layer requires an HTTP ``Request``, so this checks the ``fapiauth`` cookie's JWT by the HTTP routes' rules
    (``console_sign_in.verify_sign_in``); a refusal closes with 4401 or 4403.
    """
    try:
        return await verify_sign_in(websocket.app.state.db_session_factory, token, _WS_LOGS_PERMISSION)
    except SignInRefusedError as exc:
        raise _WsRefusedError(4000 + exc.status, exc.reason) from None


async def _ws_verify_audit(websocket: WebSocket, token: str | None) -> None:
    """Whether the sign-in still holds ``audit:read``; ``_WsRefusedError`` when not."""
    try:
        await verify_sign_in(websocket.app.state.db_session_factory, token, _AUDIT_READ)
    except SignInRefusedError as exc:
        raise _WsRefusedError(4000 + exc.status, exc.reason) from None


#: Why ``_ws_may_read_audit`` says no: refused, or not checked.
_NOT_SURE: tuple[type[BaseException], ...] = (_WsRefusedError, *UNCHECKED_ERRORS)


async def _ws_may_read_audit(websocket: WebSocket, token: str | None) -> bool:
    """Whether the tail may show the audit log's lines. A check that cannot run says no."""
    try:
        await _ws_verify_audit(websocket, token)
    except _NOT_SURE:
        return False
    return True


async def _ws_authenticate(websocket: WebSocket) -> User | None:
    """Origin, sign-in and ``logs:read`` before the socket is accepted; ``None`` once it was refused."""
    try:
        if not _ws_origin_allowed(websocket):
            raise _WsRefusedError(4403, "Origin not allowed")
        return await _ws_verify(websocket, websocket.cookies.get("fapiauth"))
    except _WsRefusedError as exc:
        await websocket.close(code=exc.code, reason=exc.reason)
        return None


async def _ws_recheck(
    websocket: WebSocket, token: str | None, upstream: Any, *, with_audit: bool = False
) -> None:
    """While the tail is open, check the caller every ``RECHECK_SEC``; close both sockets when it fails.

    A tail opened *with_audit* (the audit log's lines included) also needs ``audit:read`` to stay open.
    A database that cannot be reached (``UNCHECKED_ERRORS``) says nothing about the caller, so one such round
    in a row is skipped. ``MAX_UNCHECKED`` in a row close with 1011, and so does any other error: a check
    that could not run is no yes (ASVS 5.0 V16.5.3).
    """
    unchecked = 0
    while True:
        await asyncio.sleep(RECHECK_SEC)
        try:
            await _ws_verify(websocket, token)
            if with_audit:
                await _ws_verify_audit(websocket, token)
        except _WsRefusedError as exc:
            code, reason = exc.code, exc.reason
        except UNCHECKED_ERRORS:
            log.warning("logs.tail recheck could not reach the database", exc_info=True)
            unchecked += 1
            if unchecked < MAX_UNCHECKED:
                continue
            code, reason = 1011, "Sign-in could not be checked."
        except Exception:
            log.warning("logs.tail recheck failed", exc_info=True)
            code, reason = 1011, "Sign-in could not be checked."
        else:
            unchecked = 0
            continue
        log.info("logs.tail closed: %s", reason)
        with contextlib.suppress(Exception):
            await websocket.close(code=code, reason=reason)
        with contextlib.suppress(Exception):
            await upstream.close()
        return


_rate_buckets: dict[str, int] = defaultdict(int)

#: The longest query passed on to Loki. The console's are a few hundred characters.
MAX_QUERY_CHARS = 8192

#: LogQL's tokens, as far as the allowlist needs them: strings (``"..."`` with
#: escapes, `` `...` `` raw, ``'...'``; an unclosed one runs to the end), ``#``
#: comments, braces, names, the four matcher operators, and any other single
#: character. A token that starts always matches, and is never tried again
#: shorter, so a query is read in linear time (the regexes before took 1.3 s
#: on 8 KB of ``{``, on the event loop).
_LOGQL_TOKEN = re.compile(
    r'"(?:[^"\\]|\\.)*"?|`[^`]*`?|\'(?:[^\'\\]|\\.)*\'?|#[^\n]*|[{}]|[A-Za-z_]\w*|=~|!~|!=|=|\s+|.',
    re.DOTALL,
)
_MATCHER_OPS = frozenset({"=", "!=", "=~", "!~"})
#: What a label filter in the pipeline compares with: the matchers, and numbers', durations' and sizes'
#: comparisons (``==``, ``>=`` and ``<=`` arrive as two tokens; the first is enough).
_FILTER_OPS = _MATCHER_OPS | {">", "<"}
#: Loki's own labels for a line its parser could not read (``| json | __error__=""``): no stream's.
_PARSER_LABELS = frozenset({"__error__", "__error_details__"})


class LokiUpstreamError(Exception):
    """Wraps failures from Loki."""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        self.message = message
        self.status_code = status_code
        super().__init__(message)


def loki_headers() -> dict[str, str]:
    """What every request to Loki carries: the token its gate asks for (``loki_token``), if one is set."""
    token = settings.loki_token.strip()
    return {"Authorization": f"Bearer {token}"} if token else {}


def _loki_http_url(path: str) -> str:
    return f"{settings.loki_base_url.rstrip('/')}{path}"


def _loki_ws_url(path: str, params: dict[str, str]) -> str:
    parsed = urlparse(settings.loki_base_url)
    ws_scheme = "wss" if parsed.scheme == "https" else "ws"
    encoded = urlencode(params)
    return urlunparse((ws_scheme, parsed.netloc, path, "", encoded, ""))


def _get_correlation_id(request: Request) -> str:
    return request.headers.get("X-Request-ID") or str(uuid.uuid4())


def _allowlisted_labels() -> set[str] | None:
    return settings.logs_allowed_labels


def _enforce_rate_limit(request: Request, endpoint: str) -> None:
    client_ip = request.client.host if request.client else "unknown"
    minute_key = datetime.now(tz=UTC).strftime("%Y%m%d%H%M")
    key = f"{client_ip}:{endpoint}:{minute_key}"
    _rate_buckets[key] += 1
    if _rate_buckets[key] > _RATE_LIMIT_PER_MINUTE:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Rate limit exceeded for logs endpoint.",
        )


def _enforce_label_name_allowed(name: str) -> None:
    allowed = _allowlisted_labels()
    if allowed is None:
        return
    if name.lower() not in allowed:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Label '{name}' is not allowed.",
        )


def _extract_query_labels(query: str) -> set[str]:
    """The label names *query* selects or filters on.

    Its stream selectors' (``{...}``), read token by token, so a ``}`` inside
    a value no longer ends the selector: ``{app="}", secret=~".+"}`` matched
    on ``secret`` unseen; a quoted name before an operator counts as a label
    too. And its pipeline's label filters (``{app="x"} | secret="y"``,
    ``| status >= 500``): without them a reader could pick lines by a label
    the allowlist keeps out of selectors. A name a parser or ``label_format``
    gives (``| json a="b"``) counts as well. Line filters (``|= "a=b"``) and
    ``by (...)`` name no label filtered on.
    """
    labels: set[str] = set()
    depth = 0
    pending: str | None = None
    for tok in _LOGQL_TOKEN.findall(query):
        if tok.isspace() or tok.startswith("#"):
            continue
        if tok == "{":
            depth += 1
        elif tok == "}":
            depth = max(depth - 1, 0)
        elif (
            pending is not None
            and tok in (_MATCHER_OPS if depth else _FILTER_OPS)
            and (depth or pending.lower() not in _PARSER_LABELS)
        ):
            labels.add(pending.lower())
        if tok[0].isalpha() or tok[0] == "_":
            pending = tok
        elif depth and tok[0] in "\"`'" and len(tok) > 1:
            pending = tok[1:-1]
        else:
            pending = None
    return labels


def _enforce_query_length(query: str) -> None:
    if len(query) > MAX_QUERY_CHARS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"The query is too long: at most {MAX_QUERY_CHARS} characters.",
        )


def _enforce_query_allowlist(query: str) -> None:
    allowed = _allowlisted_labels()
    if allowed is None:
        return
    used = _extract_query_labels(query)
    disallowed = sorted(label for label in used if label not in allowed)
    if disallowed:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Disallowed labels in query: {', '.join(disallowed)}",
        )


#: A string as Loki's formatter writes one: double quotes with Go escapes, or backticks.
_FORMATTED_STRING = re.compile(r'"(?:[^"\\\n]|\\.)*"|`[^`]*`', re.DOTALL)


class _UnreadableQueryError(Exception):
    """A formatted query whose stream selectors cannot be found for sure."""


def _filter_each_selector(query: str) -> str:
    """*query* without the audit stream, and with ``_AUDIT_LINE_FILTER`` right after each stream selector.

    *query* is Loki's own formatting (:func:`_without_audit_lines`): no comments, every string closed.
    ``_AUDIT_STREAM_MATCHER`` goes into each selector, so a selector that asks for the audit stream selects
    nothing. The line filter runs before any other stage of its selector's pipeline, so no parser,
    ``line_format``, label filter or metric reaches an audit line. Anything that does not read as such a query
    is refused, never passed on: a comment, a single-quoted or unclosed string, an unbalanced brace, no
    selector at all.
    """
    out: list[str] = []
    depth = 0
    selectors = 0
    for tok in _LOGQL_TOKEN.findall(query):
        if tok.startswith(("#", "'")):
            raise _UnreadableQueryError(tok[:1])
        if tok[0] in '"`' and not _FORMATTED_STRING.fullmatch(tok):
            raise _UnreadableQueryError("string")
        if tok == "{":
            depth += 1
        elif tok == "}":
            if depth == 0:
                raise _UnreadableQueryError("}")
            depth -= 1
            if depth == 0:
                selectors += 1
                empty = next((t for t in reversed(out) if not t.isspace()), "") == "{"
                matcher = _AUDIT_STREAM_MATCHER if empty else ", " + _AUDIT_STREAM_MATCHER
                out.extend((matcher, tok, _AUDIT_LINE_FILTER))
                continue
        out.append(tok)
    if depth or not selectors:
        raise _UnreadableQueryError("selector")
    return "".join(out)


async def _without_audit_lines(query: str) -> str:
    """*query* as Loki reads it, with the audit log's lines filtered out of every stream it selects.

    Loki formats the query first (``/loki/api/v1/format_query``), so its selectors are found by Loki's own
    parser, not by a second reading of the raw text that a comment or an odd quote could mislead. A query
    Loki cannot read fails there (``LokiUpstreamError``); one whose formatting cannot be read for sure is
    refused with 400.
    """
    payload = await _request_loki_json("/loki/api/v1/format_query", params={"query": query})
    formatted = payload.get("data")
    if not isinstance(formatted, str) or not formatted.strip():
        raise LokiUpstreamError("Loki did not format the query.")
    try:
        return _filter_each_selector(formatted)
    except _UnreadableQueryError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="The query could not be read; use a stream selector and a pipeline.",
        ) from None


def _is_audit_line(line: object) -> bool:
    return not isinstance(line, str) or AUDIT_LINE_MARK in line


def _is_audit_stream(labels: object) -> bool:
    """Whether a stream's *labels* are the audit stream's (``AUDIT_STREAM_LABEL``), or cannot be read."""
    return not isinstance(labels, dict) or labels.get(AUDIT_STREAM_LABEL[0]) == AUDIT_STREAM_LABEL[1]


def _frame_without_audit_lines(message: str) -> str | None:
    """A tail frame from Loki without the audit log's lines; ``None`` when nothing is left to send.

    The line filter in the query already keeps them out; this is the second check. A frame that cannot be
    read is not sent.
    """
    try:
        frame = json.loads(message)
    except json.JSONDecodeError:
        return None
    if not isinstance(frame, dict):
        return None
    streams: list[dict[str, Any]] = []
    for stream in frame.get("streams") or []:
        if not isinstance(stream, dict) or _is_audit_stream(stream.get("stream") or {}):
            continue
        values = [
            v
            for v in stream.get("values") or []
            if isinstance(v, list) and len(v) == 2 and not _is_audit_line(v[1])
        ]
        if values:
            streams.append({**stream, "values": values})
    if not streams and not frame.get("dropped_entries"):
        return None
    return json.dumps({**frame, "streams": streams})


def _parse_time_to_ns(value: str) -> int:
    if value.isdigit():
        return int(value)
    normalized = value.replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid time value '{value}'. Use ns epoch or RFC3339.",
        ) from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return int(dt.timestamp() * 1_000_000_000)


def _time_param_ns(value: str | None, default_ns: int) -> int:
    if value is None:
        return default_ns
    return _parse_time_to_ns(value)


def _ns_to_rfc3339nano(ns_value: str) -> str:
    ns = int(ns_value)
    sec = ns // 1_000_000_000
    nanos = ns % 1_000_000_000
    dt = datetime.fromtimestamp(sec, tz=UTC)
    return f"{dt:%Y-%m-%dT%H:%M:%S}.{nanos:09d}Z"


def _maybe_parse_structured(line: str) -> dict[str, Any] | None:
    try:
        parsed = json.loads(line)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _normalize_query_range(payload: dict[str, Any], *, hide_audit: bool = False) -> dict[str, Any]:
    """Loki's answer for the console.

    *hide_audit* drops the audit stream and the audit log's lines (a second check after the query's matcher
    and line filter), and a stream left with none of its lines.
    """
    data = payload.get("data", {})
    streams_out: list[dict[str, Any]] = []
    for stream_item in data.get("result", []):
        labels = stream_item.get("stream", {}) or {}
        entries: list[dict[str, Any]] = []

        values = stream_item.get("values", [])
        if hide_audit and data.get("resultType", "streams") == "streams":
            if _is_audit_stream(labels):
                continue
            kept = [v for v in values if not _is_audit_line(v[1])]
            if values and not kept:
                continue
            values = kept
        for raw_ts, line in values:
            entry: dict[str, Any] = {
                "ts": _ns_to_rfc3339nano(str(raw_ts)),
                "line": str(line),
            }
            structured = _maybe_parse_structured(str(line))
            if structured is not None:
                entry["structured"] = structured
            entries.append(entry)

        streams_out.append({"labels": labels, "entries": entries})

    normalized: dict[str, Any] = {"streams": streams_out}
    stats = data.get("stats")
    if stats is not None:
        normalized["stats"] = stats
    return normalized


_loki_client: httpx.AsyncClient | None = None


def _get_loki_client() -> httpx.AsyncClient:
    global _loki_client
    if _loki_client is None:
        from faden_backend.services.tls import build_httpx_verify  # noqa: PLC0415

        _loki_client = httpx.AsyncClient(
            timeout=15.0,
            verify=build_httpx_verify(settings.loki_verify_tls, settings.loki_ca_bundle),
        )
    return _loki_client


async def _request_loki_json(
    path: str,
    params: dict[str, str] | None = None,
    timeout: float = 10.0,
) -> dict[str, Any]:
    url = _loki_http_url(path)
    try:
        response = await _get_loki_client().get(url, params=params, timeout=timeout, headers=loki_headers())
    except httpx.TimeoutException as exc:
        raise LokiUpstreamError("Loki request timed out.") from exc
    except httpx.HTTPError as exc:
        raise LokiUpstreamError(f"Loki connection failed: {exc}") from exc

    if response.status_code >= 400:
        detail = response.text[:300]
        raise LokiUpstreamError(
            message=f"Loki error {response.status_code}: {detail}",
            status_code=response.status_code,
        )

    try:
        payload = response.json()
    except ValueError as exc:
        raise LokiUpstreamError("Loki returned invalid JSON.") from exc
    return payload


def _raise_bad_gateway(exc: LokiUpstreamError, correlation_id: str) -> None:
    log.warning(
        "logs.loki_upstream_error correlation_id=%s status=%s message=%s",
        correlation_id,
        exc.status_code,
        exc.message,
    )
    raise HTTPException(
        status_code=status.HTTP_502_BAD_GATEWAY,
        detail=exc.message,
    ) from exc


@router.get("/labels", name="logs_labels")
async def list_labels(
    request: Request,
    _user: User = Depends(require_permission("logs", "read")),
) -> dict[str, list[str]]:
    """Return available Loki labels (optionally filtered by allowlist)."""
    correlation_id = _get_correlation_id(request)
    _enforce_rate_limit(request, "labels")
    try:
        payload = await _request_loki_json("/loki/api/v1/labels")
    except LokiUpstreamError as exc:
        _raise_bad_gateway(exc, correlation_id)

    labels = payload.get("data", []) or []
    allowed = _allowlisted_labels()
    if allowed is not None:
        labels = [label for label in labels if str(label).lower() in allowed]
    log.info("logs.labels correlation_id=%s count=%s", correlation_id, len(labels))
    return {"labels": sorted(str(label) for label in labels)}


@router.get("/label/{name}/values", name="logs_label_values")
async def list_label_values(
    name: str,
    request: Request,
    _user: User = Depends(require_permission("logs", "read")),
) -> dict[str, Any]:
    """Return values for one label name."""
    correlation_id = _get_correlation_id(request)
    _enforce_rate_limit(request, "label_values")
    _enforce_label_name_allowed(name)
    try:
        payload = await _request_loki_json(f"/loki/api/v1/label/{quote(name)}/values")
    except LokiUpstreamError as exc:
        _raise_bad_gateway(exc, correlation_id)
    values = payload.get("data", []) or []
    log.info(
        "logs.label_values correlation_id=%s label=%s count=%s",
        correlation_id,
        name,
        len(values),
    )
    return {"label": name, "values": sorted(str(value) for value in values)}


#: A Loki label name, as the selector syntax allows one.
_LABEL_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

#: Labels no one filters by: Loki's own, and per-container ids.
_INTERNAL_LABELS = frozenset({"__stream_shard__", "container_id"})

#: How many values one label may offer; past this a picker is useless anyway.
_MAX_VALUES_PER_LABEL = 500


def _selector(selected: dict[str, str], *, excluding: str | None = None) -> str | None:
    """A stream selector for *selected*, leaving out *excluding*."""
    parts = []
    for name, value in sorted(selected.items()):
        if name == excluding or not value:
            continue
        escaped = value.replace("\\", "\\\\").replace('"', '\\"')
        parts.append(f'{name}="{escaped}"')
    return "{" + ",".join(parts) + "}" if parts else None


@router.get("/filters", name="logs_filters")
async def list_filters(
    request: Request,
    start: str | None = Query(default=None),
    end: str | None = Query(default=None),
    sel: list[str] = Query(default=[]),
    _user: User = Depends(require_permission("logs", "read")),
) -> dict[str, Any]:
    """Every label present in the range, each with the values it can take.

    The logs page built its filters from a fixed list of five label names and
    loaded each one's values across all time, so a model's logs -- whose
    streams carry ``app`` / ``deployment`` / ``replica`` and no ``container``
    -- could not be filtered at all. Here the labels come from what is
    actually in the range, and each label's values are narrowed by the *other*
    selections (``sel=host:192.0.2.71``), so picking a machine leaves only
    that machine's sources, deployments and levels to choose from.

    Loki answers label questions from its index, which is coarser than a
    query: a value can appear whose last line is somewhat older than *start*.
    """
    correlation_id = _get_correlation_id(request)
    _enforce_rate_limit(request, "filters")
    now = datetime.now(tz=UTC)
    start_ns = _time_param_ns(start, int((now - timedelta(hours=1)).timestamp() * 1_000_000_000))
    end_ns = _time_param_ns(end, int(now.timestamp() * 1_000_000_000))

    selected: dict[str, str] = {}
    for item in sel:
        name, _, value = item.partition(":")
        if not _LABEL_NAME.match(name):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Invalid label '{name}'.")
        _enforce_label_name_allowed(name)
        selected[name] = value

    window = {"start": str(start_ns), "end": str(end_ns)}
    try:
        payload = await _request_loki_json("/loki/api/v1/labels", params=window)
    except LokiUpstreamError as exc:
        _raise_bad_gateway(exc, correlation_id)
    names = [str(n) for n in (payload.get("data") or []) if str(n) not in _INTERNAL_LABELS]
    allowed = _allowlisted_labels()
    if allowed is not None:
        names = [n for n in names if n.lower() in allowed]

    async def values_of(name: str) -> tuple[str, list[str]]:
        params = dict(window)
        scope = _selector(selected, excluding=name)
        if scope:
            params["query"] = scope
        try:
            data = await _request_loki_json(f"/loki/api/v1/label/{quote(name)}/values", params=params)
        except LokiUpstreamError:
            return name, []
        values = sorted({str(v) for v in (data.get("data") or [])})
        return name, values[:_MAX_VALUES_PER_LABEL]

    import asyncio  # noqa: PLC0415

    results = await asyncio.gather(*(values_of(n) for n in names))
    labels = {name: values for name, values in results if values}
    log.info("logs.filters correlation_id=%s labels=%s", correlation_id, len(labels))
    return {"labels": labels}


@router.get("/query_range", name="logs_query_range")
async def query_range(
    request: Request,
    query: str = Query(..., min_length=1),
    start: str | None = Query(default=None),
    end: str | None = Query(default=None),
    limit: int | None = Query(default=None, ge=1),
    direction: Literal["BACKWARD", "FORWARD"] = Query(default="BACKWARD"),
    user: User = Depends(require_permission("logs", "read")),
    rbac_dao: RbacDAO = Depends(),
) -> dict[str, Any]:
    """Proxy Loki query_range and normalize response for frontend consumption.

    Without ``audit:read`` the audit log's lines are left out (``_without_audit_lines``).
    """
    correlation_id = _get_correlation_id(request)
    _enforce_rate_limit(request, "query_range")
    _enforce_query_length(query)
    _enforce_query_allowlist(query)
    hide_audit = not (user.is_superuser or await rbac_dao.has_permission(user.id, *_AUDIT_READ))

    now = datetime.now(tz=UTC)
    default_end_ns = int(now.timestamp() * 1_000_000_000)
    default_start_ns = int((now - timedelta(minutes=15)).timestamp() * 1_000_000_000)
    start_ns = _time_param_ns(start, default_start_ns)
    end_ns = _time_param_ns(end, default_end_ns)
    if start_ns > end_ns:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="start must be <= end",
        )

    bounded_limit = limit if limit is not None else settings.logs_default_limit
    bounded_limit = max(1, min(bounded_limit, settings.logs_max_limit))

    params = {
        "query": query,
        "start": str(start_ns),
        "end": str(end_ns),
        "limit": str(bounded_limit),
        "direction": direction,
    }

    try:
        if hide_audit:
            params["query"] = await _without_audit_lines(query)
        payload = await _request_loki_json("/loki/api/v1/query_range", params=params)
    except LokiUpstreamError as exc:
        _raise_bad_gateway(exc, correlation_id)

    normalized = _normalize_query_range(payload, hide_audit=hide_audit)
    log.info(
        "logs.query_range correlation_id=%s direction=%s limit=%s streams=%s",
        correlation_id,
        direction,
        bounded_limit,
        len(normalized.get("streams", [])),
    )
    return normalized


async def _ws_tail_query(websocket: WebSocket, query: str) -> str | None:
    """*query* without the audit log's lines; ``None`` once the socket was closed because it could not be."""
    try:
        return await _without_audit_lines(query)
    except LokiUpstreamError as exc:
        log.warning("logs.tail query not formatted: %s", exc.message)
        await websocket.close(code=1011, reason="Loki could not read the query.")
    except HTTPException as exc:
        await websocket.close(code=4400, reason=str(exc.detail))
    return None


@router.websocket("/tail")
async def tail_logs(
    websocket: WebSocket,
    query: str = Query(..., min_length=1),
) -> None:
    """
    Stream tail messages from Loki to the browser via backend websocket proxy.

    Loki currently publishes JSON frames for tail updates. The endpoint forwards
    each frame as-is so the frontend can parse/shape it as needed. Without
    ``audit:read`` the audit log's lines are left out, in the query and in each frame.
    """
    user = await _ws_authenticate(websocket)
    if user is None:
        return
    _enforce_query_length(query)
    _enforce_query_allowlist(query)
    token = websocket.cookies.get("fapiauth")
    with_audit = await _ws_may_read_audit(websocket, token)
    sent: str | None = query if with_audit else await _ws_tail_query(websocket, query)
    if sent is None:
        return
    await websocket.accept()

    ws_url = _loki_ws_url("/loki/api/v1/tail", {"query": sent})
    watch: asyncio.Task[None] | None = None
    try:
        async with websockets.connect(
            ws_url, ping_interval=20, ping_timeout=20, additional_headers=loki_headers() or None,
        ) as loki_ws:
            watch = asyncio.create_task(_ws_recheck(websocket, token, loki_ws, with_audit=with_audit))
            async for message in loki_ws:
                text = message.decode("utf-8", errors="replace") if isinstance(message, bytes) else message
                frame = text if with_audit else _frame_without_audit_lines(text)
                if frame is not None:
                    await websocket.send_text(frame)
    except WebSocketDisconnect:
        return
    except Exception as exc:
        log.warning("logs.tail upstream failure: %s", exc)
        with contextlib.suppress(Exception):
            await websocket.close(code=1011, reason="Upstream Loki tail failed.")
    finally:
        if watch is not None:
            watch.cancel()
