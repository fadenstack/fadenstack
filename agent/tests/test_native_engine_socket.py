"""An engine serves on a private Unix socket: who may open it, and when the agent refuses it."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path

import httpx
import psutil
import pytest

from faden_agent.model_tls import OWNERS_FILE, NativeBackend
from faden_agent.native import NativeError, listeners
from faden_agent.native import proc as procs
from faden_agent.native.engine_socket import EngineSocket, SocketRefused, folder_problem
from faden_agent.native_proxy import NativeProxy, ProxyLimits
from tests.test_native_proxy import Pki, Rig, Upstream, _mac_tls, _ok, free_port, pki  # noqa: F401 - the fixture
from tests.test_native_worker import (  # noqa: F401 - the fixtures
    DEP,
    _fake_env_keys,
    _gone,
    _kids,
    _manager,
    _payload,
    _settle,
    _until,
    env,
)

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="Unix sockets and accounts")


@contextlib.contextmanager
def served(path: Path, mode: int = 0o600) -> Iterator[socket.socket]:
    with socket.socket(socket.AF_UNIX) as sock:
        sock.bind(str(path))
        path.chmod(mode)
        sock.listen()
        sock.setblocking(False)
        yield sock


@pytest.fixture()
def folder() -> Iterator[Path]:
    path = Path(tempfile.mkdtemp(prefix="fn-es-", dir="/tmp"))  # 0700, and short enough for a socket
    yield path
    path.chmod(0o700)
    shutil.rmtree(path)


# ── the look before each connection ───────────────────────────────


@pytest.mark.asyncio
async def test_a_socket_of_this_account_in_a_private_folder_is_used(folder: Path) -> None:
    engine = EngineSocket(folder / "api.sock")
    with served(engine.path) as sock:
        assert engine.problem() is None
        assert engine.recorded().problem() is None
        _reader, writer = await engine.recorded().connect()
        assert sock.accept()
        writer.close()


@pytest.mark.parametrize("mode", [0o755, 0o750, 0o770, 0o777, 0o711])
@pytest.mark.asyncio
async def test_a_folder_others_can_enter_is_refused_and_nothing_connects(folder: Path, mode: int) -> None:
    engine = EngineSocket(folder / "api.sock")
    with served(engine.path) as sock:
        folder.chmod(mode)
        with pytest.raises(SocketRefused, match="not 0700"):
            await engine.connect()
        with pytest.raises(BlockingIOError):
            sock.accept()


@pytest.mark.parametrize("mode", [0o666, 0o660, 0o606, 0o601])
def test_a_socket_others_can_open_is_refused(folder: Path, mode: int) -> None:
    with served(folder / "api.sock", mode):
        assert "other accounts could open it" in (EngineSocket(folder / "api.sock").problem() or "")


def test_what_is_not_a_socket_or_not_there_is_refused(folder: Path) -> None:
    engine = EngineSocket(folder / "api.sock")
    assert "cannot be found" in (engine.problem() or "")
    engine.path.write_text("")
    assert "not a socket" in (engine.problem() or "")
    engine.path.unlink()
    with served(folder / "other.sock"):
        engine.path.symlink_to(folder / "other.sock")  # a link is looked at itself, not followed
        assert "not a socket" in (engine.problem() or "")


def test_a_folder_that_is_a_link_is_refused(folder: Path) -> None:
    (folder / "real").mkdir(mode=0o700)
    (folder / "link").symlink_to(folder / "real")
    with served(folder / "real" / "api.sock"):
        assert EngineSocket(folder / "real" / "api.sock").problem() is None
        assert "not this account's own" in (EngineSocket(folder / "link" / "api.sock").problem() or "")


@pytest.mark.asyncio
async def test_another_socket_at_the_same_path_is_refused_once_the_engine_was_ready(folder: Path) -> None:
    path = folder / "api.sock"
    with served(path):
        engine = EngineSocket(path).recorded()
        os.rename(path, folder / "old.sock")  # kept, so that its inode number is not used again
        with served(path) as other:
            with pytest.raises(SocketRefused, match="not the one it made"):
                await engine.connect()
            with pytest.raises(BlockingIOError):
                other.accept()


def test_a_folder_below_one_others_can_write_to_is_no_place_for_a_socket(folder: Path) -> None:
    assert folder_problem(folder) is None  # /tmp is writable for everyone, but sticky
    inner = folder / "a" / "b"
    inner.mkdir(parents=True, mode=0o700)
    for mode in (0o777, 0o770, 0o722):
        (folder / "a").chmod(mode)
        assert "can be written by other accounts" in (folder_problem(inner) or ""), oct(mode)
    (folder / "a").chmod(0o755)
    assert folder_problem(inner) is None
    assert "cannot be read" in (folder_problem(folder / "missing") or "")


def test_a_folder_below_one_of_another_account_is_no_place_for_a_socket(folder: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    if os.getuid() == 0:
        pytest.skip("every folder here belongs to root")
    monkeypatch.setattr(os, "getuid", lambda: 4242)
    assert "belongs to another account" in (folder_problem(folder) or "")


# ── an engine ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_an_engine_serves_on_its_socket_and_on_no_port(env) -> None:  # noqa: F811
    paths, models, snap = env
    manager = _manager(paths, models)
    port = free_port()
    try:
        started = await manager.start_native_worker(_payload(snap, port))
        assert (await _settle(manager))["state"] == "ready"
        record = json.loads(paths.worker_record(DEP).read_text())
        engine = manager.engine_socket(port)
        assert engine is not None and engine.path == paths.engine_socket(DEP) == Path(record["socket"])
        info = engine.path.lstat()
        assert stat.S_ISSOCK(info.st_mode) and stat.S_IMODE(info.st_mode) & 0o077 == 0
        assert engine.made == (info.st_dev, info.st_ino) == tuple(record["socket_id"])
        for part in (engine.path.parent, engine.path.parent.parent, paths.root):
            assert stat.S_IMODE(part.lstat().st_mode) == 0o700
        async with httpx.AsyncClient(transport=httpx.AsyncHTTPTransport(uds=str(engine.path))) as client:
            assert (await client.get("http://localhost/v1/models")).status_code == 200
        # The number the server gave names the engine; nothing answers on it.
        with pytest.raises(ConnectionRefusedError):
            socket.create_connection(("127.0.0.1", port), timeout=2)
        leader = psutil.Process(started["pid"])
        assert [item for proc in (leader, *leader.children(recursive=True)) for item in listeners.listening(proc)] == []
        assert manager.engine_socket(port + 1) is None
        assert manager.capabilities()["native_engine_socket"] is True
    finally:
        await manager.stop_native_worker({"deployment_id": DEP, "grace_s": 1})
        await manager.close()
    assert not paths.engine_socket(DEP).exists() and manager.engine_socket(port) is None


@pytest.mark.asyncio
async def test_another_program_on_the_number_does_not_stop_a_start_and_is_never_asked(env) -> None:  # noqa: F811
    paths, models, snap = env
    manager = _manager(paths, models)
    with socket.socket() as other:
        other.bind(("127.0.0.1", 0))
        other.listen()
        other.setblocking(False)
        try:
            await manager.start_native_worker(_payload(snap, other.getsockname()[1]))
            assert (await _settle(manager))["state"] == "ready"
            with pytest.raises(BlockingIOError):
                other.accept()
        finally:
            await manager.stop_native_worker({"deployment_id": DEP, "grace_s": 1})
            await manager.close()


@pytest.mark.asyncio
async def test_no_engine_starts_where_another_account_could_replace_its_folder(env) -> None:  # noqa: F811
    paths, models, snap = env
    manager = _manager(paths, models)
    paths.root.parent.chmod(0o777)
    try:
        with pytest.raises(NativeError, match="can be written by other accounts") as err:
            await manager.start_native_worker(_payload(snap, free_port()))
        assert err.value.error_code == "socket_folder"
        assert not paths.worker_record(DEP).exists()
    finally:
        paths.root.parent.chmod(0o700)
        await manager.close()


@pytest.mark.asyncio
async def test_an_engine_whose_socket_is_gone_or_open_to_others_is_stopped_and_may_be_started_again(env) -> None:  # noqa: F811
    paths, models, snap = env
    manager = _manager(paths, models)
    manager.listener_check_interval_s = 0.2
    try:
        for generation, spoil, said in (
            (1, lambda: paths.engine_socket(DEP).unlink(), "cannot be found"),
            (2, lambda: paths.tmp(DEP).chmod(0o755), "not 0700"),
        ):
            started = await manager.start_native_worker(_payload(snap, free_port(), generation=generation))
            assert (await _settle(manager))["state"] == "ready"
            spoil()
            assert await _until(lambda: _gone([started["pid"]]))
            status = await manager.native_worker_status({"deployment_id": DEP})
            assert status["state"] == "failed" and said in status["last_error"]
            assert "refused" not in status  # the server starts it again by itself
    finally:
        await manager.stop_native_worker({"deployment_id": DEP, "grace_s": 1})
        await manager.close()


# ── adoption after a restart of the agent ─────────────────────────


def _older_agents(record: dict, _paths) -> None:  # noqa: ANN001
    """As agent 0.3.0 wrote it: a port, no socket."""
    del record["socket"], record["socket_id"]


def _elsewhere(record: dict, paths) -> None:  # noqa: ANN001
    record["socket"] = str(paths.root / "workers" / "api.sock")


def _unknown(record: dict, _paths) -> None:  # noqa: ANN001
    record["socket_id"] = None


def _other_socket(_record: dict, paths) -> None:  # noqa: ANN001
    path = paths.engine_socket(DEP)
    path.rename(path.with_name("old.sock"))
    subprocess.run([sys.executable, "-c", (
        "import os, socket, sys; os.umask(0o077); socket.socket(socket.AF_UNIX).bind(sys.argv[1])"
    ), str(path)], check=True)


def _open_folder(_record: dict, paths) -> None:  # noqa: ANN001
    paths.tmp(DEP).chmod(0o755)


def _open_socket(_record: dict, paths) -> None:  # noqa: ANN001
    paths.engine_socket(DEP).chmod(0o666)


def _open_parent(_record: dict, paths) -> None:  # noqa: ANN001
    paths.root.parent.chmod(0o777)


@pytest.mark.parametrize(("spoil", "said"), [
    (_older_agents, "an earlier version of the agent started it on a network port"),
    (_elsewhere, "not where this agent puts it"),
    (_unknown, "does not say which socket"),
    (_other_socket, "not the one it made"),
    (_open_folder, "not 0700"),
    (_open_socket, "other accounts could open it"),
    (_open_parent, "can be written by other accounts"),
])
@pytest.mark.asyncio
async def test_an_engine_whose_socket_is_not_the_recorded_private_one_is_ended_not_adopted(env, spoil, said: str) -> None:  # noqa: F811
    paths, models, snap = env
    first = _manager(paths, models)
    port = free_port()
    started = await first.start_native_worker(_payload(snap, port))
    assert (await _settle(first))["state"] == "ready"
    kids = _kids(paths, port)
    await first.close()
    record = json.loads(paths.worker_record(DEP).read_text())
    spoil(record, paths)
    paths.worker_record(DEP).write_text(json.dumps(record))

    second = _manager(paths, models)
    try:
        assert await second.reconcile() == {"adopted": [], "failed": [DEP]}
        assert _gone([started["pid"], *kids])
        assert second.engine_socket(port) is None
        status = await second.native_worker_status({"deployment_id": DEP})
        assert status["state"] == "failed" and said in status["last_error"]
        assert "refused" not in status  # so the server starts it again
        paths.root.parent.chmod(0o700)
        await second.start_native_worker(_payload(snap, port, generation=2))
        assert (await _settle(second))["state"] == "ready"
    finally:
        await second.stop_native_worker({"deployment_id": DEP, "grace_s": 1})
        await second.close()


@pytest.mark.asyncio
async def test_an_adopted_engine_is_reached_through_the_same_socket_and_its_folder_stays_private(env, pki: Pki, tmp_path: Path) -> None:  # noqa: F811
    paths, models, snap = env
    first = _manager(paths, models)
    number, public = free_port(), free_port()
    started = await first.start_native_worker(_payload(snap, number))
    assert (await _settle(first))["state"] == "ready"
    before = first.engine_socket(number)
    await first.close()

    second = _manager(paths, models)
    tls = _mac_tls(pki, tmp_path)
    tls._backend = NativeBackend(tls, NativeProxy(  # noqa: SLF001
        ProxyLimits(), bind_hosts=("127.0.0.1",), engine_socket=second.engine_socket))
    try:
        assert await second.reconcile() == {"adopted": [DEP], "failed": []}
        assert second.engine_socket(number) == before
        assert stat.S_IMODE(paths.tmp(DEP).lstat().st_mode) == 0o700
        await tls.ensure_route(public, number, owner=DEP, generation=1)
        answer = await asyncio.to_thread(_ask, pki, public)
        assert answer.startswith(b"HTTP/1.1 200") and b"qwen3-0.6b" in answer
        assert (await second.native_worker_status({"deployment_id": DEP}))["pid"] == started["pid"]
    finally:
        tls._backend.proxy.stop()  # noqa: SLF001
        await second.stop_native_worker({"deployment_id": DEP, "grace_s": 1})
        await second.close()


# ── the proxy ─────────────────────────────────────────────────────


def _ask(pki: Pki, port: int, path: str = "/v1/models") -> bytes:  # noqa: F811
    rig = Rig.__new__(Rig)
    rig.pki, rig.port = pki, port
    return rig.exchange(f"GET {path} HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n".encode())


@pytest.mark.asyncio
@pytest.mark.parametrize("owners", ["kept", "lost", "damaged"])
async def test_a_route_never_falls_back_to_a_program_on_the_port(pki: Pki, tmp_path: Path, owners: str) -> None:  # noqa: F811
    """With no engine, another program that listens on the number would otherwise get the prompts."""
    tls = _mac_tls(pki, tmp_path)
    with socket.socket() as other:
        other.bind(("127.0.0.1", 0))
        other.listen()
        other.setblocking(False)
        public = free_port()
        try:
            await tls.ensure_route(public, other.getsockname()[1], owner="dep", generation=1)
            if owners == "lost":
                tls._path(OWNERS_FILE).unlink()  # noqa: SLF001
            elif owners == "damaged":
                tls._path(OWNERS_FILE).write_text("{")  # noqa: SLF001
            await tls._backend.apply()  # noqa: SLF001 - as the minute's refresh and a restart do
            assert (await asyncio.to_thread(_ask, pki, public)).startswith(b"HTTP/1.1 502")
            with pytest.raises(BlockingIOError):
                other.accept()
        finally:
            tls._backend.proxy.stop()  # noqa: SLF001


def test_a_refused_socket_is_a_502_and_the_engine_is_not_asked(pki: Pki) -> None:  # noqa: F811
    up = Upstream(_ok)
    rig = Rig(pki, up)
    try:
        assert _ask(pki, rig.port).startswith(b"HTTP/1.1 200")
        asked = len(up.requests)
        up.folder.chmod(0o755)
        assert _ask(pki, rig.port).startswith(b"HTTP/1.1 502")
        assert len(up.requests) == asked
        up.folder.chmod(0o700)
        assert _ask(pki, rig.port).startswith(b"HTTP/1.1 200")
    finally:
        rig.close()


def test_a_records_socket_is_checked_before_root_acts_on_it() -> None:
    record = {"pid": 4242, "started_at": 1.0, "cmd_sha256": "sha256:" + "0" * 64}
    assert procs.validate(record)["socket"] is None
    assert procs.validate({**record, "socket": "/a/api.sock"})["socket"] == "/a/api.sock"
    for bad in ("api.sock", 7, ["/a"], "/" + "a" * 2000):
        with pytest.raises(procs.BadRecord, match="socket"):
            procs.validate({**record, "socket": bad})
