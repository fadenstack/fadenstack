# ruff: noqa: SLF001, PLR0917
"""A running request's steps, live (``/api/admin/observability/live/{trace_id}``): who may watch, and what they see.

A stand-in gateway worker answers the watch on Redis (fakeredis) as ``gateway/.../trace_live.py`` does. The
caller sees their own request; with ``observability:read``, anyone's; someone else's ends as ``not_running``
(ASVS 5.0 V8.2.1, V8.2.2). No event names the tenant or the user, and a step that breaks the step contract is
dropped (V2.2.1). Another site's page is refused (V3.5.1), and a caller who may no longer watch is cut off
(V7.4.1).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import uuid
from collections.abc import AsyncIterator
from typing import Any

import jwt
import pytest
from fakeredis import FakeServer
from fakeredis.aioredis import FakeRedis
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette import status

from faden_backend.db.dao.rbac_dao import RbacDAO
from faden_backend.db.models.users import User
from faden_backend.services.observability import live as live_module
from faden_backend.services.observability.live import WATCH_CHANNEL, LiveTraces, channel
from faden_backend.settings import settings
from faden_backend.web.api.admin.observability import views
from tests.usage_fixtures import person, sign_in

pytestmark = pytest.mark.anyio()

TRACE = "trace-live-1"
URL = f"/api/admin/observability/live/{TRACE}"

STEPS = [
    {"id": "request", "kind": "request", "status": "running", "started_ms": 0,
     "attrs": {"endpoint": "/v1/chat/completions", "stream": True}},
    {"id": "s1", "kind": "model.call", "status": "running", "parent_id": "request", "started_ms": 20},
]
STEP = {"id": "s1", "kind": "model.call", "status": "ok", "parent_id": "request", "started_ms": 20,
        "duration_ms": 610, "attrs": {"tokens": 42, "ttft_ms": 95}}
DONE = [{**STEPS[0], "status": "ok", "duration_ms": 640}, STEP]


def _full(step: dict[str, Any]) -> dict[str, Any]:
    """A step as the backend passes it on: every field of the step contract."""
    return {"parent_id": None, "started_ms": None, "duration_ms": None, "label": None, "attrs": None,
            "reason": None, **step}


def _events(user_id: str, *, broken: bool = False) -> list[dict[str, Any]]:
    """What the gateway worker running the request publishes: a snapshot, a step, the stored steps."""
    who = {"tenant_id": "tenant-1", "user_id": user_id}
    out: list[dict[str, Any]] = [{"type": "snapshot", **who, "elapsed_ms": 30, "steps": STEPS}]
    if broken:
        out.append({"type": "step", **who, "elapsed_ms": 40, "step": {"id": "s1", "kind": "model.call",
                                                                       "status": "done"}})
        out.append({"type": "launch", **who, "elapsed_ms": 50, "steps": STEPS})
    out += [{"type": "step", **who, "elapsed_ms": 630, "step": STEP},
            {"type": "done", **who, "elapsed_ms": 640, "steps": DONE}]
    return out


def _sse(body: str) -> list[tuple[str, Any]]:
    """The events of a server-sent event stream, without its comment lines."""
    out: list[tuple[str, Any]] = []
    for block in body.split("\n\n"):
        if not block or block.startswith(":"):
            continue
        fields = dict(line.split(": ", 1) for line in block.split("\n"))
        out.append((fields["event"], json.loads(fields["data"])))
    return out


@pytest.fixture
def server() -> FakeServer:
    return FakeServer()


@pytest.fixture
def live(fastapi_app: FastAPI, server: FakeServer) -> LiveTraces:
    traces = LiveTraces(FakeRedis(server=server))
    fastapi_app.state.live_traces = traces
    return traces


@contextlib.asynccontextmanager
async def _gateway(server: FakeServer, events: list[dict[str, Any]]) -> AsyncIterator[list[dict[str, Any]]]:
    """A gateway worker that runs ``TRACE``: when a watch for it comes, it publishes *events* once."""
    redis = FakeRedis(server=server)
    sub = redis.pubsub()
    await sub.subscribe(WATCH_CHANNEL)
    asked: list[dict[str, Any]] = []

    async def answer() -> None:
        sent = False
        while True:
            message = await sub.get_message(ignore_subscribe_messages=True, timeout=0.05)
            if message is None:
                await asyncio.sleep(0.01)
                continue
            ask = json.loads(message["data"])
            asked.append(ask)
            if ask == {"op": "watch", "trace_id": TRACE} and not sent:
                sent = True
                for event in events:
                    await redis.publish(channel(TRACE), json.dumps(event))

    task = asyncio.create_task(answer())
    try:
        yield asked
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        await sub.aclose()
        await redis.aclose()


async def _with(db: AsyncSession, *permissions: tuple[str, str]) -> User:
    """A signed-in person holding only *permissions*, through a custom role."""
    user = await person(db, f"l-{uuid.uuid4().hex[:6]}@example.com")
    rbac = RbacDAO(db)
    known = {(p.resource, p.action): p.id for p in await rbac.list_permissions()}
    role = await rbac.create_role(f"live-{uuid.uuid4().hex[:6]}", None, [known[p] for p in permissions])
    await rbac.assign_role(user.id, role.id)
    await db.flush()
    return user


@pytest.fixture
async def debugger(fastapi_app: FastAPI, dbsession: AsyncSession) -> User:
    """Someone with the chat's debug panel (``chat.debug:read``) and not the Requests tab."""
    user = await _with(dbsession, ("chat.debug", "read"))
    sign_in(fastapi_app, user)
    return user


# -- who may open it ---------------------------------------------------------------------------


async def test_without_the_debug_permission_it_is_refused(
    fastapi_app: FastAPI, client: AsyncClient, dbsession: AsyncSession, live: LiveTraces,
) -> None:
    sign_in(fastapi_app, await person(dbsession, "viewer-live@example.com", roles=["viewer"]))

    response = await client.get(URL)

    assert response.status_code == status.HTTP_403_FORBIDDEN


@pytest.mark.parametrize("trace_id", ["x" * 129, "a%20b", "a%2Fb", "%3Cscript%3E", "a%0A"])
async def test_a_trace_id_the_gateway_never_makes_is_not_found(
    client: AsyncClient, debugger: User, live: LiveTraces, trace_id: str,
) -> None:
    response = await client.get(f"/api/admin/observability/live/{trace_id}")

    assert response.status_code == status.HTTP_404_NOT_FOUND


async def test_another_sites_page_is_refused(client: AsyncClient, debugger: User, live: LiveTraces) -> None:
    response = await client.get(URL, headers={"Origin": "https://elsewhere.example"})

    assert response.status_code == status.HTTP_403_FORBIDDEN


async def test_without_redis_the_live_trace_is_unavailable(
    fastapi_app: FastAPI, client: AsyncClient, debugger: User,
) -> None:
    assert (await client.get(URL)).status_code == status.HTTP_503_SERVICE_UNAVAILABLE, "no live service"

    fastapi_app.state.live_traces = LiveTraces(None)
    response = await client.get(URL)

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert response.json()["detail"] == "live_unavailable"


# -- what they see -----------------------------------------------------------------------------


async def test_the_caller_sees_their_request_run_and_end_without_whose_it_is(
    client: AsyncClient, debugger: User, live: LiveTraces, server: FakeServer,
) -> None:
    async with _gateway(server, _events(str(debugger.id), broken=True)) as asked:
        response = await client.get(URL, headers={"Origin": "http://test"})

    assert response.status_code == status.HTTP_200_OK, response.text
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.headers["cache-control"] == "no-store"
    assert _sse(response.text) == [
        ("snapshot", {"elapsed_ms": 30, "steps": [_full(s) for s in STEPS]}),
        ("step", {"elapsed_ms": 630, "step": _full(STEP)}),
        ("done", {"elapsed_ms": 640, "steps": [_full(s) for s in DONE]}),
    ], "the broken step and the unknown event are dropped"
    assert "tenant" not in response.text
    assert str(debugger.id) not in response.text
    assert asked == [{"op": "watch", "trace_id": TRACE}], "a watch, and no unwatch that would cut off others"
    assert not live._open, "the closed stream no longer counts"


async def test_someone_elses_request_ends_as_not_running(
    client: AsyncClient, debugger: User, live: LiveTraces, server: FakeServer, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(live_module, "FIRST_EVENT_SEC", 0.3)

    async with _gateway(server, _events(str(uuid.uuid4()))):
        response = await client.get(URL)

    assert _sse(response.text) == [("not_running", {})]


@pytest.mark.parametrize("who", ["observability_reader", "superuser"])
async def test_the_requests_tab_permission_sees_anyones_request(
    fastapi_app: FastAPI, client: AsyncClient, dbsession: AsyncSession, live: LiveTraces, server: FakeServer,
    who: str,
) -> None:
    if who == "superuser":
        user = await person(dbsession, "root-live@example.com", superuser=True)
    else:
        user = await _with(dbsession, ("chat.debug", "read"), ("observability", "read"))
    sign_in(fastapi_app, user)

    async with _gateway(server, _events(str(uuid.uuid4()))):
        response = await client.get(URL)

    assert [kind for kind, _ in _sse(response.text)] == ["snapshot", "step", "done"]


async def test_past_the_limit_of_open_streams_the_answer_is_busy(
    client: AsyncClient, debugger: User, live: LiveTraces, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(live_module, "MAX_PER_PERSON", 0)

    response = await client.get(URL)

    assert response.status_code == status.HTTP_200_OK
    assert _sse(response.text) == [("busy", {})]
    assert not live._open


async def test_a_caller_who_may_no_longer_watch_is_cut_off(
    fastapi_app: FastAPI, client: AsyncClient, debugger: User, live: LiveTraces, server: FakeServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(live_module, "RECHECK_SEC", 0.2)
    fastapi_app.state.db_session_factory = factory = object()
    checked: list[tuple[Any, uuid.UUID]] = []

    async def refused(given: Any, _token: str | None, user_id: uuid.UUID) -> bool:
        checked.append((given, user_id))
        return False

    monkeypatch.setattr(views, "_may_still_watch", refused)
    snapshot_only = _events(str(debugger.id))[:1]

    async with _gateway(server, snapshot_only):
        response = await client.get(URL)

    assert [kind for kind, _ in _sse(response.text)] == ["snapshot", "ended"]
    assert checked == [(factory, debugger.id)]


async def test_two_rechecks_in_a_row_that_cannot_run_end_the_stream(
    fastapi_app: FastAPI, client: AsyncClient, debugger: User, live: LiveTraces, server: FakeServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(live_module, "RECHECK_SEC", 0.2)
    fastapi_app.state.db_session_factory = object()
    verdicts: list[bool | None] = [None, True, None, None]

    async def unreachable(_factory: Any, _token: str | None, _user_id: uuid.UUID) -> bool | None:
        return verdicts.pop(0)

    monkeypatch.setattr(views, "_may_still_watch", unreachable)

    async with _gateway(server, _events(str(debugger.id))[:1]):
        response = await client.get(URL)

    assert [kind for kind, _ in _sse(response.text)] == ["snapshot", "ended"]
    assert not verdicts, "one unchecked round passes, and a passed round starts the count again"


# -- the check while a stream is open --------------------------------------------------------


class _Session:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def __aenter__(self) -> AsyncSession:
        return self._session

    async def __aexit__(self, *exc: object) -> None:
        return None


def _token(user: User) -> str:
    return jwt.encode(
        {"sub": str(user.id), "aud": ["fastapi-users:auth"], "iat": 1_700_000_000, "jti": uuid.uuid4().hex},
        settings.users_secret,
        algorithm="HS256",
    )


async def test_the_recheck_follows_the_sign_in_and_the_permission(dbsession: AsyncSession) -> None:
    def factory() -> _Session:
        return _Session(dbsession)

    allowed = await _with(dbsession, ("chat.debug", "read"))
    other = await person(dbsession, "no-debug-live@example.com", roles=["viewer"])

    assert await views._may_still_watch(factory, _token(allowed), allowed.id) is True
    assert await views._may_still_watch(factory, _token(other), other.id) is False
    someone = await _with(dbsession, ("chat.debug", "read"))
    assert await views._may_still_watch(factory, _token(someone), allowed.id) is False, "a cookie not the caller's"
    assert await views._may_still_watch(factory, "not-a-token", allowed.id) is False
    assert await views._may_still_watch(factory, None, allowed.id) is True, "signed in without the cookie"
    assert await views._may_still_watch(factory, None, other.id) is False

    allowed.is_active = False
    await dbsession.flush()
    assert await views._may_still_watch(factory, _token(allowed), allowed.id) is False
    assert await views._may_still_watch(factory, None, allowed.id) is False


@pytest.mark.parametrize(
    "error",
    [ConnectionError("database down"), OperationalError("SELECT 1", {}, OSError("database down"))],
    ids=["connection", "operational"],
)
async def test_a_database_that_cannot_be_reached_leaves_the_round_unchecked(
    dbsession: AsyncSession, error: Exception,
) -> None:
    def broken() -> _Session:
        raise error

    user = await _with(dbsession, ("chat.debug", "read"))

    assert await views._may_still_watch(broken, _token(user), user.id) is None
    assert await views._may_still_watch(broken, None, user.id) is None


async def test_any_other_error_in_the_recheck_is_a_no(dbsession: AsyncSession) -> None:
    def buggy() -> _Session:
        raise AttributeError("a bug, not an outage")

    user = await _with(dbsession, ("chat.debug", "read"))

    assert await views._may_still_watch(buggy, _token(user), user.id) is False
    assert await views._may_still_watch(buggy, None, user.id) is False
