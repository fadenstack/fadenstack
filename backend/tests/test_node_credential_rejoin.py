"""A machine that joins again keeps one credential: the new one.

Enrolment upserts the machine by ``agent_id`` and mints it a credential. It used
to leave the machine's earlier credentials working, with no expiry, so a copy
of an old one (an earlier install, a rebuilt box, a disk image) went on acting
as the machine. Now a rejoin revokes the machine's other credentials, on both
ways in (enrolment token and approval in the browser), and a stream still open
on a revoked credential is closed before anything more is sent on it
(ASVS 5.0 V7.4.1). A rotation revokes the old credential too, but the agent
that rotated keeps its stream: only a rejoin closes the machine's sessions.
"""

from __future__ import annotations

import asyncio
import importlib.util
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from faden_backend.db.dao.node_control_dao import NodeControlDAO
from faden_backend.db.dependencies import get_db_session
from faden_backend.db.models.node_control import InfraNode, InfraNodeCredential, InfraNodeSession
from faden_backend.services.nodes import service as service_module
from faden_backend.services.nodes.service import NodeControlService
from faden_backend.settings import settings

pytestmark = pytest.mark.anyio()


def _service(session: AsyncSession) -> NodeControlService:
    return NodeControlService(
        NodeControlDAO(session),
        pepper=settings.machine_pepper,
        enrollment_ttl_minutes=60,
        default_command_timeout_sec=60,
    )


def _caps() -> dict[str, Any]:
    return {"machine": "aarch64", "gpu_count": 1}


async def _by_token(service: NodeControlService, agent_id: str, host: str = "192.0.2.10") -> dict[str, Any]:
    token = await service.create_enrollment_token(issued_by=None, note=None)
    return await service.enroll_node(
        enrollment_token=token["token"],
        agent_id=agent_id,
        host=host,
        capabilities=_caps(),
        version="0.3.0",
    )


async def _by_approval(
    service: NodeControlService, agent_id: str, host: str = "192.0.2.20"
) -> dict[str, Any]:
    asked = await service.request_join(
        agent_id=agent_id,
        host=host,
        capabilities=_caps(),
        version="0.3.0",
        source_ip=host,
    )
    await service.decide_join_request(request_id=uuid.UUID(asked["id"]), approve=True, decided_by=None)
    return await service.collect_join_result(
        request_id=uuid.UUID(asked["id"]), poll_secret=asked["poll_secret"]
    )


async def _works(service: NodeControlService, credential: str) -> bool:
    try:
        await service.authenticate_agent(authorization=f"Bearer {credential}")
    except PermissionError:
        return False
    return True


class _Wakes:
    """Stands in for the command notifier: records which machines' streams were woken."""

    def __init__(self) -> None:
        self.nodes: list[str] = []

    async def notify(self, session: AsyncSession, node_id: uuid.UUID | str) -> None:
        self.nodes.append(str(node_id))


@pytest.fixture
def wakes(monkeypatch: pytest.MonkeyPatch) -> _Wakes:
    recorder = _Wakes()
    monkeypatch.setattr(service_module, "get_command_notifier", lambda: recorder)
    return recorder


# ── both ways in ────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("first", "second"),
    [
        (_by_token, _by_token),
        (_by_approval, _by_approval),
        (_by_token, _by_approval),
        (_by_approval, _by_token),
    ],
)
async def test_a_rejoin_revokes_the_machines_earlier_credential(
    dbsession: AsyncSession,
    wakes: _Wakes,
    first: Any,
    second: Any,
) -> None:
    service = _service(dbsession)
    agent_id = f"box-{uuid.uuid4().hex[:8]}"
    old = await first(service, agent_id)
    assert await _works(service, old["credential"])

    new = await second(service, agent_id, host="192.0.2.99")

    assert new["node_id"] == old["node_id"], "the machine comes back as itself"
    assert await _works(service, new["credential"])
    assert not await _works(service, old["credential"]), "the earlier credential must stop working"
    # Its stream, if one is open, is woken to find that out.
    assert wakes.nodes == [old["node_id"]]


async def test_every_earlier_credential_goes_not_just_the_last(
    dbsession: AsyncSession, wakes: _Wakes
) -> None:
    service = _service(dbsession)
    agent_id = f"box-{uuid.uuid4().hex[:8]}"
    first = await _by_token(service, agent_id)
    # A rotation leaves the machine one active credential; a stray second one is made by hand here.
    node = (await dbsession.execute(select(InfraNode).where(InfraNode.agent_id == agent_id))).scalar_one()
    await NodeControlDAO(dbsession).create_credential(
        node_id=node.id,
        credential_id=uuid.uuid4(),
        secret_hash="x" * 64,
    )
    await _by_approval(service, agent_id)

    active = (
        (
            await dbsession.execute(
                select(InfraNodeCredential).where(
                    InfraNodeCredential.node_id == node.id,
                    InfraNodeCredential.revoked_at.is_(None),
                ),
            )
        )
        .scalars()
        .all()
    )
    assert len(active) == 1
    assert not await _works(service, first["credential"])


async def test_a_first_join_revokes_nothing_and_wakes_nothing(dbsession: AsyncSession, wakes: _Wakes) -> None:
    service = _service(dbsession)
    joined = await _by_token(service, f"box-{uuid.uuid4().hex[:8]}")
    assert await _works(service, joined["credential"])
    assert wakes.nodes == []


async def test_another_machines_credential_is_untouched(dbsession: AsyncSession, wakes: _Wakes) -> None:
    service = _service(dbsession)
    other = await _by_token(service, f"other-{uuid.uuid4().hex[:8]}")
    agent_id = f"box-{uuid.uuid4().hex[:8]}"
    await _by_token(service, agent_id)
    await _by_approval(service, agent_id)
    assert await _works(service, other["credential"])


async def test_a_revoked_credential_cannot_rotate_itself_into_a_fresh_one(
    dbsession: AsyncSession,
    wakes: _Wakes,
) -> None:
    service = _service(dbsession)
    agent_id = f"box-{uuid.uuid4().hex[:8]}"
    old = await _by_token(service, agent_id)
    await _by_token(service, agent_id)
    with pytest.raises(PermissionError):
        await service.rotate_credential(authorization=f"Bearer {old['credential']}")


# ── what a revoked credential can still reach over HTTP: nothing ──


class _SessionScope:
    """``app.state.db_session_factory`` for the node-file routes, on the test's session."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def __aenter__(self) -> AsyncSession:
        return self._session

    async def __aexit__(self, *exc: object) -> None:
        return None


@pytest.fixture
async def machine_routes(dbsession: AsyncSession, wakes: _Wakes) -> Any:
    from faden_backend.web.api.admin.system.views import router as system_router
    from faden_backend.web.api.node_files.views import router as node_files_router

    app = FastAPI()
    app.include_router(system_router, prefix="/api/admin/system")
    app.include_router(node_files_router, prefix="/api")
    app.dependency_overrides[get_db_session] = lambda: dbsession
    app.state.db_session_factory = lambda: _SessionScope(dbsession)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client


async def test_after_a_rejoin_the_old_credential_is_refused_by_the_machine_routes(
    dbsession: AsyncSession,
    machine_routes: AsyncClient,
) -> None:
    service = _service(dbsession)
    agent_id = f"box-{uuid.uuid4().hex[:8]}"
    old = await _by_token(service, agent_id)
    new = await _by_approval(service, agent_id)
    await dbsession.commit()

    def auth(credential: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {credential}"}

    # The new credential works: the control for the refusals below.
    assert (
        await machine_routes.get("/api/node-files/whoami", headers=auth(new["credential"]))
    ).status_code == 200

    old_auth = auth(old["credential"])
    assert (await machine_routes.get("/api/node-files/whoami", headers=old_auth)).status_code == 401
    assert (await machine_routes.get("/api/node-files/server-trust", headers=old_auth)).status_code == 401
    assert (await machine_routes.get("/api/node-files/hf-token", headers=old_auth)).status_code == 401
    rotate = await machine_routes.post("/api/admin/system/nodes/credentials/rotate", headers=old_auth)
    assert rotate.status_code == 401
    # Refused before the reference is even looked at: any reference will do.
    secret = await machine_routes.get("/api/admin/system/nodes/secrets/raycp:any", headers=old_auth)
    assert secret.status_code == 401


# ── a stream that is open when its credential is revoked ──────────


class _HandlerSession:
    """The test's database session as the stream handler's own: commit flushes, close does nothing."""

    def __init__(self, inner: AsyncSession) -> None:
        self._inner = inner
        self.expire_on_commit = False

    def __getattr__(self, name: str):  # noqa: ANN204
        return getattr(self._inner, name)

    async def commit(self) -> None:
        await self._inner.flush()

    async def rollback(self) -> None:
        return None

    async def close(self) -> None:
        return None


class _Socket:
    """A websocket that runs *hook* before handing over its first frame, then disconnects."""

    def __init__(self, session: AsyncSession, frames: list[dict], hook: Any = None) -> None:
        self.app = SimpleNamespace(state=SimpleNamespace(db_session_factory=lambda: _HandlerSession(session)))
        self.headers = {"authorization": "Bearer test"}
        self.client = None
        self.sent: list[dict] = []
        self.closed: tuple[int, str] | None = None
        self._frames = list(frames)
        self._hook = hook

    async def accept(self) -> None:
        return None

    async def send_json(self, data: dict) -> None:
        self.sent.append(data)

    async def receive_json(self) -> dict:
        from fastapi import WebSocketDisconnect

        if self._hook is not None:
            hook, self._hook = self._hook, None
            await hook()
        if not self._frames:
            raise WebSocketDisconnect(code=1000)
        return self._frames.pop(0)

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.closed = (code, reason)


HEARTBEAT = {"type": "heartbeat", "seq": 1, "status": "healthy", "version": "0.3.0", "capabilities": {}}


async def _stream(
    dbsession: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    *,
    while_open: str | None,
    revoke_before_session: bool = False,
) -> tuple[InfraNode, _Socket]:
    from faden_backend.web.api.admin.system.views import system_node_stream

    dao = NodeControlDAO(dbsession)
    node = InfraNode(
        agent_id=f"agent-{uuid.uuid4().hex[:8]}", host="192.0.2.80", status="healthy", capabilities_json={}
    )
    dbsession.add(node)
    await dbsession.flush()
    credential = await dao.create_credential(
        node_id=node.id, credential_id=uuid.uuid4(), secret_hash="x" * 64
    )
    await dbsession.flush()

    async def authenticate(self: NodeControlService, *, authorization: str | None) -> Any:
        return node, credential

    monkeypatch.setattr(NodeControlService, "authenticate_agent", authenticate)

    async def revoke() -> None:
        # Committed from another session: the handler's objects are not told.
        await dbsession.execute(
            update(InfraNodeCredential)
            .where(InfraNodeCredential.id == credential.id)
            .values(revoked_at=InfraNodeCredential.issued_at)
            .execution_options(synchronize_session=False),
        )

    async def rejoin() -> None:
        # What a rejoin commits: the machine's credentials revoked, its open sessions closed.
        await revoke()
        await dbsession.execute(
            update(InfraNodeSession)
            .where(InfraNodeSession.node_id == node.id, InfraNodeSession.disconnected_at.is_(None))
            .values(disconnected_at=InfraNodeSession.connected_at)
            .execution_options(synchronize_session=False),
        )

    hooks = {"rejoin": rejoin, "rotation": revoke, None: None}
    if revoke_before_session:
        # Signed in (``authenticate`` above hands back the credential), then revoked before the session is made.
        await revoke()
    socket = _Socket(dbsession, [HEARTBEAT], hook=hooks[while_open])
    await system_node_stream(socket)  # type: ignore[arg-type]
    return node, socket


async def test_a_stream_ended_by_a_rejoin_is_closed_and_sent_nothing_more(
    dbsession: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    node, socket = await _stream(dbsession, monkeypatch, while_open="rejoin")

    assert [frame["type"] for frame in socket.sent] == ["hello_ack"]
    assert socket.closed is not None and socket.closed[0] == 4401
    # The heartbeat that arrived on the revoked credential was not applied.
    await dbsession.refresh(node)
    assert node.last_seen is None
    sessions = (
        (await dbsession.execute(select(InfraNodeSession).where(InfraNodeSession.node_id == node.id)))
        .scalars()
        .all()
    )
    for row in sessions:
        await dbsession.refresh(row)
    assert all(row.disconnected_at is not None for row in sessions)


async def test_a_stream_whose_credential_still_works_is_left_open(
    dbsession: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    node, socket = await _stream(dbsession, monkeypatch, while_open=None)

    assert socket.closed is None  # the agent left (disconnect); the server closed nothing
    await dbsession.refresh(node)
    assert node.last_seen is not None


async def test_a_rotation_leaves_the_stream_of_the_agent_that_rotated_open(
    dbsession: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The agent rotates every 12 hours on an open stream. Closing it would mark
    # the machine offline each time; it connects with the new credential next time.
    node, socket = await _stream(dbsession, monkeypatch, while_open="rotation")

    assert socket.closed is None
    await dbsession.refresh(node)
    assert node.last_seen is not None, "the heartbeat after the rotation was applied"


async def test_a_stream_whose_credential_was_revoked_since_its_sign_in_gets_no_session(
    dbsession: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    node, socket = await _stream(dbsession, monkeypatch, while_open=None, revoke_before_session=True)

    assert socket.sent == [], "no hello_ack, so no queued command goes out"
    assert socket.closed is not None and socket.closed[0] == 4401
    sessions = (
        (await dbsession.execute(select(InfraNodeSession).where(InfraNodeSession.node_id == node.id)))
        .scalars()
        .all()
    )
    assert sessions == []


async def test_a_rejoin_closes_the_machines_open_stream_sessions(
    dbsession: AsyncSession, wakes: _Wakes
) -> None:
    service = _service(dbsession)
    agent_id = f"box-{uuid.uuid4().hex[:8]}"
    old = await _by_token(service, agent_id)
    node, credential = await service.authenticate_agent(authorization=f"Bearer {old['credential']}")
    first = await service.create_stream_session(node=node, credential=credential)
    rotated = await service.rotate_credential(authorization=f"Bearer {old['credential']}")
    # A stream opened before the rotation stays open on the old credential...
    assert await NodeControlDAO(dbsession).session_is_open(first.id)
    assert not await service.stream_credential_was_revoked(credential_id=credential.id, session_id=first.id)

    await _by_approval(service, agent_id)

    # ...until the machine joins again: then every open session of it ends.
    assert not await NodeControlDAO(dbsession).session_is_open(first.id)
    assert await service.stream_credential_was_revoked(credential_id=credential.id, session_id=first.id)
    assert not await _works(service, rotated["credential"])


# ── a rejoin racing a stream that is being opened (two real connections) ──


async def _committed_machine(maker: async_sessionmaker[AsyncSession]) -> tuple[uuid.UUID, uuid.UUID]:
    async with maker() as setup:
        node = InfraNode(
            agent_id=f"race-{uuid.uuid4().hex[:8]}", host="192.0.2.81", status="healthy", capabilities_json={}
        )
        setup.add(node)
        await setup.flush()
        credential = await NodeControlDAO(setup).create_credential(
            node_id=node.id, credential_id=uuid.uuid4(), secret_hash="x" * 64
        )
        await setup.commit()
        return node.id, credential.id


async def _rejoin(session: AsyncSession, node_id: uuid.UUID) -> tuple[int, int]:
    """What ``_provision_node`` does to a known machine, in that order, then commits."""
    dao = NodeControlDAO(session)
    revoked = await dao.revoke_node_credentials(node_id)
    closed = await dao.close_node_sessions(node_id)
    await session.commit()
    return revoked, closed


async def _drop(maker: async_sessionmaker[AsyncSession], node_id: uuid.UUID) -> None:
    async with maker() as cleanup:
        await cleanup.execute(delete(InfraNode).where(InfraNode.id == node_id))
        await cleanup.commit()


async def test_a_rejoin_waits_for_a_session_being_opened_and_then_closes_it(_engine: AsyncEngine) -> None:
    maker = async_sessionmaker(_engine, expire_on_commit=False)
    node_id, credential_id = await _committed_machine(maker)
    stream, rejoin = maker(), maker()
    try:
        dao = NodeControlDAO(stream)
        assert await dao.lock_active_credential(credential_id) is not None
        opened = await dao.create_session(node_id=node_id, credential_id=credential_id)
        await stream.flush()

        racing = asyncio.create_task(_rejoin(rejoin, node_id))
        await asyncio.sleep(0.5)
        assert not racing.done(), "the rejoin must wait for the credential row the stream holds"

        await stream.commit()
        assert await asyncio.wait_for(racing, timeout=10) == (1, 1), (
            "it then sees the new session and closes it"
        )
        async with maker() as check:
            assert not await NodeControlDAO(check).session_is_open(opened.id)
    finally:
        for session in (stream, rejoin):
            await session.rollback()
            await session.close()
        await _drop(maker, node_id)


async def test_a_stream_opened_while_a_rejoin_commits_is_refused(_engine: AsyncEngine) -> None:
    maker = async_sessionmaker(_engine, expire_on_commit=False)
    node_id, credential_id = await _committed_machine(maker)
    stream, rejoin = maker(), maker()
    try:
        rejoin_dao = NodeControlDAO(rejoin)
        assert await rejoin_dao.revoke_node_credentials(node_id) == 1  # holds the row until it commits

        racing = asyncio.create_task(NodeControlDAO(stream).lock_active_credential(credential_id))
        await asyncio.sleep(0.5)
        assert not racing.done(), "the stream must wait for the rejoin"

        await rejoin_dao.close_node_sessions(node_id)
        await rejoin.commit()
        assert await asyncio.wait_for(racing, timeout=10) is None, "then the credential no longer works"
    finally:
        for session in (stream, rejoin):
            await session.rollback()
            await session.close()
        await _drop(maker, node_id)


# ── the one-time migration for machines that joined again before this release ──

MIGRATION = (
    Path(__file__).resolve().parent.parent
    / "faden_backend"
    / "db"
    / "migrations"
    / "versions"
    / "2026-12-20-17-00_cr3d0n3.py"
)


async def _migrate(dbsession: AsyncSession, step: str) -> None:
    """Run the migration's *step* on the test database, inside the test's transaction."""
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    spec = importlib.util.spec_from_file_location("cr3d0n3", MIGRATION)
    assert spec is not None and spec.loader is not None
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    assert (migration.revision, migration.down_revision) == ("cr3d0n3", "gr4nt3d")

    def run(sync_conn: Any) -> None:
        with Operations.context(MigrationContext.configure(sync_conn)):
            getattr(migration, step)()

    connection = await dbsession.connection()
    await connection.run_sync(run)


async def test_the_migration_keeps_each_machines_newest_credential_and_closes_the_rest(
    dbsession: AsyncSession,
) -> None:
    dao = NodeControlDAO(dbsession)
    now = datetime.now(tz=UTC)
    rejoined = InfraNode(
        agent_id=f"old-{uuid.uuid4().hex[:8]}", host="192.0.2.90", status="healthy", capabilities_json={}
    )
    single = InfraNode(
        agent_id=f"one-{uuid.uuid4().hex[:8]}", host="192.0.2.91", status="healthy", capabilities_json={}
    )
    dbsession.add_all([rejoined, single])
    await dbsession.flush()

    def credential(node: InfraNode, days_ago: int, *, revoked: bool = False) -> InfraNodeCredential:
        when = now - timedelta(days=days_ago)
        row = InfraNodeCredential(
            id=uuid.uuid4(),
            node_id=node.id,
            secret_hash="x" * 64,
            issued_at=when,
            revoked_at=when if revoked else None,
        )
        dbsession.add(row)
        return row

    oldest, older, newest = credential(rejoined, 30), credential(rejoined, 10), credential(rejoined, 1)
    long_gone = credential(rejoined, 40, revoked=True)
    only = credential(single, 50)
    await dbsession.flush()
    on_older = await dao.create_session(node_id=rejoined.id, credential_id=older.id)
    on_newest = await dao.create_session(node_id=rejoined.id, credential_id=newest.id)
    await dbsession.flush()
    long_gone_at = long_gone.revoked_at

    async def revoked_at(row: InfraNodeCredential) -> datetime | None:
        query = select(InfraNodeCredential.revoked_at).where(InfraNodeCredential.id == row.id)
        return (await dbsession.execute(query)).scalar_one()

    await _migrate(dbsession, "upgrade")

    assert await revoked_at(newest) is None, "the machine keeps its newest credential"
    assert await revoked_at(only) is None, "a machine with one credential is left alone, however old it is"
    assert await revoked_at(oldest) is not None
    assert await revoked_at(older) is not None
    assert await revoked_at(long_gone) == long_gone_at, "an earlier revocation keeps its time"
    assert not await dao.session_is_open(on_older.id), "a session on a revoked credential is closed"
    assert await dao.session_is_open(on_newest.id)

    # Running it again changes nothing, and the downgrade gives no credential back.
    await _migrate(dbsession, "upgrade")
    assert await revoked_at(newest) is None
    await _migrate(dbsession, "downgrade")
    assert await revoked_at(older) is not None
