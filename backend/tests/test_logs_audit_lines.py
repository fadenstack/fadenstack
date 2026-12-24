# ruff: noqa: SLF001
"""The log viewer shows the audit log's lines only to those who may read the audit log.

Each audit event is also written to the log as ``AUDIT {...}``, with the person's e-mail and IP address
(``services/audit/chain.py``). ``logs:read`` (viewers, operators) does not include ``audit:read``, so the
viewer filters those lines out for them: in the query, through Loki's own formatting, and in the answer.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import uuid
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI, HTTPException
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession
from starlette import status

from faden_backend.db.dao.rbac_dao import RbacDAO
from faden_backend.db.models.users import User, current_active_user
from faden_backend.settings import settings
from faden_backend.web.api.logs import views
from tests.test_logs_tail_auth import _Socket, _token, _Upstream, _user

AUDIT_LINE = (
    '2026-12-22 10:00:00.000 | INFO | faden_backend.services.audit.chain:_copy:270 - AUDIT {"action":"auth.sign_in.failed",'
    '"actor_email":"someone@example.test","client_ip":"192.0.2.5"}'
)
PLAIN_LINE = "2026-12-22 10:00:00.001 | INFO | faden_backend.web:x:1 - a plain line"
#: How each stream selector ends for someone without audit:read: the audit stream left out by its label
#: (Alloy's log_stream="audit"), then the line filter for lines stored without the label.
CLOSE = ', log_stream!="audit"} != "AUDIT {"'


# ── The query ────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("formatted", "sent"),
    [
        ('{container="faden-backend"}', '{container="faden-backend"' + CLOSE),
        (
            '{container="faden-backend"} |= "x" | json | line_format "{{.a}} }"',
            '{container="faden-backend"' + CLOSE + ' |= "x" | json | line_format "{{.a}} }"',
        ),
        (
            'sum by (level)(count_over_time({app="a"} | json[5m])) / sum(count_over_time({app="b"}[5m]))',
            'sum by (level)(count_over_time({app="a"'
            + CLOSE
            + ' | json[5m])) / sum(count_over_time({app="b"'
            + CLOSE
            + "[5m]))",
        ),
        ('{app="}{"} |= `{`', '{app="}{"' + CLOSE + " |= `{`"),
        ('{app="a\\"}"}', '{app="a\\"}"' + CLOSE),
        # Asking for the audit stream by name selects nothing.
        ('{log_stream="audit"}', '{log_stream="audit"' + CLOSE),
        ("{ }", '{ log_stream!="audit"} != "AUDIT {"'),
    ],
)
def test_each_stream_selector_gets_the_line_filter_first(formatted: str, sent: str) -> None:
    assert views._filter_each_selector(formatted) == sent


@pytest.mark.parametrize(
    "formatted",
    [
        "vector(1)",  # no selector
        '{app="a"} # {app="b"}',  # a comment: Loki's formatting has none
        "{app='a'}",  # single quotes: not Loki's
        '{app="a} |= "x"',  # an unclosed string
        '{app="a"',  # an unclosed selector
        '{app="a"}}',
        '{app="a\nb"}',
    ],
)
def test_a_formatted_query_that_cannot_be_read_for_sure_is_refused(formatted: str) -> None:
    with pytest.raises(views._UnreadableQueryError):
        views._filter_each_selector(formatted)


@pytest.mark.anyio
async def test_loki_formats_the_query_before_the_filter_goes_in(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[tuple[str, dict[str, str]]] = []

    async def fake(path: str, params: dict[str, str] | None = None, timeout: float = 10.0) -> dict[str, Any]:
        asked.append((path, dict(params or {})))
        # Loki drops comments: a selector a raw reading would take for a string is found.
        return {"status": "success", "data": '{container="faden-backend"}'}

    monkeypatch.setattr(views, "_request_loki_json", fake)
    query = '/* " */ {container="faden-backend"} /* " */'
    assert await views._without_audit_lines(query) == '{container="faden-backend"' + CLOSE
    assert asked == [("/loki/api/v1/format_query", {"query": query})]


@pytest.mark.anyio
@pytest.mark.parametrize(
    "answer", [{"data": ""}, {"data": None}, {"status": "success"}, {"data": "vector(1)"}]
)
async def test_no_usable_formatting_means_no_query(
    monkeypatch: pytest.MonkeyPatch, answer: dict[str, Any]
) -> None:
    async def fake(path: str, params: dict[str, str] | None = None, timeout: float = 10.0) -> dict[str, Any]:
        return answer

    monkeypatch.setattr(views, "_request_loki_json", fake)
    with pytest.raises((views.LokiUpstreamError, HTTPException)):
        await views._without_audit_lines('{app="a"}')


# ── The query_range route ───────────────────────────────────────────────────────


@pytest.fixture
def loki(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, str]]]:
    """Loki: formats ``{job="api"}`` as it is, and answers with one audit line and one plain line."""
    asked: list[tuple[str, dict[str, str]]] = []
    monkeypatch.setattr(settings, "logs_allowed_labels_raw", None)

    async def fake(path: str, params: dict[str, str] | None = None, timeout: float = 10.0) -> dict[str, Any]:
        asked.append((path, dict(params or {})))
        if path == "/loki/api/v1/format_query":
            return {"status": "success", "data": (params or {})["query"]}
        return {
            "data": {
                "resultType": "streams",
                "result": [
                    {
                        "stream": {"container": "faden-backend"},
                        "values": [["1", AUDIT_LINE], ["2", PLAIN_LINE]],
                    },
                    {
                        "stream": {"container": "faden-backend", "only": "audit"},
                        "values": [["3", AUDIT_LINE]],
                    },
                ],
            }
        }

    monkeypatch.setattr(views, "_request_loki_json", fake)
    return asked


def _sign_in(app: FastAPI, *, superuser: bool, audit_read: bool) -> None:
    user = MagicMock(spec=User)
    user.id = uuid.uuid4()
    user.is_active = user.is_verified = True
    user.is_superuser = superuser

    async def has_permission(_user_id: uuid.UUID, resource: str, action: str) -> bool:
        return (resource, action) == ("logs", "read") or (
            audit_read and (resource, action) == ("audit", "read")
        )

    dao = MagicMock(spec=RbacDAO)
    dao.has_permission = AsyncMock(side_effect=has_permission)
    app.dependency_overrides[current_active_user] = lambda: user
    app.dependency_overrides[RbacDAO] = lambda: dao


@pytest.fixture
def clean_overrides(fastapi_app: FastAPI) -> Any:
    yield fastapi_app
    fastapi_app.dependency_overrides.pop(current_active_user, None)
    fastapi_app.dependency_overrides.pop(RbacDAO, None)


def _lines(body: dict[str, Any]) -> list[str]:
    return [e["line"] for s in body["streams"] for e in s["entries"]]


@pytest.mark.anyio
async def test_without_audit_read_the_audit_lines_stay_out(
    clean_overrides: FastAPI, client: AsyncClient, loki: list
) -> None:
    _sign_in(clean_overrides, superuser=False, audit_read=False)
    resp = await client.get(clean_overrides.url_path_for("logs_query_range"), params={"query": '{job="api"}'})
    assert resp.status_code == status.HTTP_200_OK
    assert [path for path, _ in loki] == ["/loki/api/v1/format_query", "/loki/api/v1/query_range"]
    assert loki[1][1]["query"] == '{job="api"' + CLOSE
    # And the answer is checked again: a stream of audit lines only goes as a whole.
    assert _lines(resp.json()) == [PLAIN_LINE]
    assert [s["labels"] for s in resp.json()["streams"]] == [{"container": "faden-backend"}]


@pytest.mark.anyio
@pytest.mark.parametrize(("superuser", "audit_read"), [(True, False), (False, True)])
async def test_with_audit_read_the_query_goes_as_it_is(
    clean_overrides: FastAPI, client: AsyncClient, loki: list, superuser: bool, audit_read: bool
) -> None:
    _sign_in(clean_overrides, superuser=superuser, audit_read=audit_read)
    resp = await client.get(clean_overrides.url_path_for("logs_query_range"), params={"query": '{job="api"}'})
    assert resp.status_code == status.HTTP_200_OK
    assert [path for path, _ in loki] == ["/loki/api/v1/query_range"]
    assert loki[0][1]["query"] == '{job="api"}'
    assert _lines(resp.json()) == [AUDIT_LINE, PLAIN_LINE, AUDIT_LINE]


@pytest.mark.anyio
async def test_a_query_loki_cannot_format_is_not_run(
    clean_overrides: FastAPI, client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _sign_in(clean_overrides, superuser=False, audit_read=False)
    monkeypatch.setattr(settings, "logs_allowed_labels_raw", None)
    asked: list[str] = []

    async def fake(path: str, params: dict[str, str] | None = None, timeout: float = 10.0) -> dict[str, Any]:
        asked.append(path)
        raise views.LokiUpstreamError("Loki error 400: parse error", status_code=400)

    monkeypatch.setattr(views, "_request_loki_json", fake)
    resp = await client.get(clean_overrides.url_path_for("logs_query_range"), params={"query": "{job='api'}"})
    assert resp.status_code == status.HTTP_502_BAD_GATEWAY
    assert asked == ["/loki/api/v1/format_query"]


@pytest.mark.anyio
async def test_a_metric_answer_is_passed_on(
    clean_overrides: FastAPI, client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _sign_in(clean_overrides, superuser=False, audit_read=False)
    monkeypatch.setattr(settings, "logs_allowed_labels_raw", None)

    async def fake(path: str, params: dict[str, str] | None = None, timeout: float = 10.0) -> dict[str, Any]:
        if path == "/loki/api/v1/format_query":
            return {"data": (params or {})["query"]}
        return {"data": {"resultType": "matrix", "result": [{"metric": {}, "values": [[1, "4"]]}]}}

    monkeypatch.setattr(views, "_request_loki_json", fake)
    query = 'sum(count_over_time({job="api"}[5m]))'
    resp = await client.get(clean_overrides.url_path_for("logs_query_range"), params={"query": query})
    assert resp.status_code == status.HTTP_200_OK
    assert _lines(resp.json()) == ["4"]


# ── The live tail ────────────────────────────────────────────────────────────────


def test_a_tail_frame_loses_its_audit_lines() -> None:
    frame = {
        "streams": [
            {"stream": {"c": "b"}, "values": [["1", AUDIT_LINE], ["2", PLAIN_LINE]]},
            {"stream": {"c": "a"}, "values": [["3", AUDIT_LINE]]},
        ],
        "dropped_entries": None,
    }
    out = views._frame_without_audit_lines(json.dumps(frame))
    assert out is not None
    assert json.loads(out)["streams"] == [{"stream": {"c": "b"}, "values": [["2", PLAIN_LINE]]}]


#: A line of the audit stream without the mark: the label alone keeps it out.
UNMARKED_PART = '"metadata_json":{"note":"x"}}'
AUDIT_STREAM = {"container": "faden-backend", "log_stream": "audit"}


def test_the_audit_stream_goes_whole_from_a_tail_frame() -> None:
    frame = {
        "streams": [
            {"stream": AUDIT_STREAM, "values": [["1", UNMARKED_PART]]},
            {"stream": {"container": "faden-backend"}, "values": [["2", PLAIN_LINE]]},
        ],
    }
    out = views._frame_without_audit_lines(json.dumps(frame))
    assert out is not None
    assert json.loads(out)["streams"] == [{"stream": {"container": "faden-backend"}, "values": [["2", PLAIN_LINE]]}]
    assert views._frame_without_audit_lines(json.dumps({"streams": frame["streams"][:1]})) is None


def test_the_audit_stream_goes_whole_from_an_answer() -> None:
    payload = {
        "data": {
            "resultType": "streams",
            "result": [
                {"stream": AUDIT_STREAM, "values": [["1", UNMARKED_PART]]},
                {"stream": {"container": "faden-backend"}, "values": [["2", PLAIN_LINE]]},
            ],
        }
    }
    hidden = views._normalize_query_range(payload, hide_audit=True)
    assert [s["labels"] for s in hidden["streams"]] == [{"container": "faden-backend"}]
    shown = views._normalize_query_range(payload, hide_audit=False)
    assert [s["labels"] for s in shown["streams"]] == [AUDIT_STREAM, {"container": "faden-backend"}]


def test_alloy_labels_the_backends_audit_lines_as_the_viewer_expects() -> None:
    # The label the viewer leaves out must be the one Alloy gives, for both containers that write audit lines.
    config = (Path(__file__).resolve().parents[2] / "shared" / "alloy" / "config.alloy").read_text(encoding="utf-8")
    source = config.split('loki.source.docker "dockerlogs" {', 1)[1].split("}", 1)[0]
    assert "forward_to = [loki.process.audit_stream.receiver]" in source
    stage = config.split('loki.process "audit_stream" {', 1)[1]
    assert "forward_to = [loki.write.default.receiver]" in stage
    assert 'selector = "{container=~\\"faden-backend|faden-backend-worker\\"} |= \\"AUDIT {\\""' in stage
    assert views.AUDIT_LINE_MARK == "AUDIT {"
    name, value = views.AUDIT_STREAM_LABEL
    assert f'{name} = "{value}",' in stage.split("stage.static_labels", 1)[1]


@pytest.mark.parametrize(
    "message",
    [
        json.dumps({"streams": [{"stream": {}, "values": [["1", AUDIT_LINE]]}]}),
        json.dumps({"streams": [{"stream": {}, "values": [["1", 5], ["2"], "x"]}]}),
        "not json",
        "[]",
    ],
)
def test_a_frame_with_nothing_left_or_that_cannot_be_read_is_not_sent(message: str) -> None:
    assert views._frame_without_audit_lines(message) is None


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("role", "superuser", "sees"),
    [
        ("operator", False, False),
        ("viewer", False, False),
        ("auditor", False, True),
        ("admin", False, True),
        (None, True, True),
    ],
)
async def test_the_tail_shows_audit_lines_only_with_audit_read(
    dbsession: AsyncSession, role: str | None, superuser: bool, sees: bool
) -> None:
    user = await _user(dbsession, role, superuser=superuser)
    assert await views._ws_may_read_audit(_Socket(dbsession, _token(user)), _token(user)) is sees  # type: ignore[arg-type]


@pytest.mark.anyio
async def test_the_audit_check_says_no_when_the_database_cannot_be_asked(dbsession: AsyncSession) -> None:
    def down() -> Any:
        raise ConnectionError("down")

    user = await _user(dbsession, "admin")
    ws = _Socket(dbsession, _token(user))
    ws.app.state.db_session_factory = down
    assert await views._ws_may_read_audit(ws, _token(user)) is False  # type: ignore[arg-type]


@pytest.mark.anyio
async def test_a_tail_with_audit_lines_closes_when_audit_read_goes(
    dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = await _user(dbsession, "auditor")
    rbac = RbacDAO(dbsession)
    await rbac.assign_role(user.id, (await rbac.get_role_by_name("viewer")).id)  # logs:read stays
    ws = _Socket(dbsession, _token(user))
    upstream = _Upstream()
    monkeypatch.setattr(views, "RECHECK_SEC", 0.01)

    watch = asyncio.create_task(views._ws_recheck(ws, _token(user), upstream, with_audit=True))  # type: ignore[arg-type]
    await asyncio.sleep(0.05)
    assert not watch.done()

    await rbac.remove_role(user.id, (await rbac.get_role_by_name("auditor")).id)
    with contextlib.suppress(asyncio.TimeoutError):
        await asyncio.wait_for(watch, timeout=2)
    assert ws.closed is not None
    assert ws.closed[0] == 4403
    assert upstream.closed


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("error", "code"),
    [
        (views.LokiUpstreamError("Loki error 400: parse error", status_code=400), 1011),
        (HTTPException(status_code=400, detail="The query could not be read."), 4400),
    ],
)
async def test_a_tail_query_that_cannot_be_filtered_is_not_opened(
    dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch, error: Exception, code: int
) -> None:
    async def fail(_query: str) -> str:
        raise error

    monkeypatch.setattr(views, "_without_audit_lines", fail)
    ws = _Socket(dbsession, None)
    assert await views._ws_tail_query(ws, '{job="api"}') is None  # type: ignore[arg-type]
    assert ws.closed is not None
    assert ws.closed[0] == code
    assert not ws.accepted
