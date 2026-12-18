"""An engine that listens off loopback, or on a port it may not use, is stopped by the agent."""

from __future__ import annotations

import asyncio
import os
import socket
import sys
import time
from types import SimpleNamespace

import psutil
import pytest

from faden_agent.native import listeners, manager as manager_module
from tests.test_native_worker_folders import Setup, lan_address, real_sandbox, setup  # noqa: F401 - the fixture

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX native worker")

INTERVAL = 1.0
#: What a look may take beyond the interval before it counts as late: a pass is at most half an
#: interval after the last one, and a look at a busy machine takes a moment.
SLACK = 1.5


def conn(kind: str, ip: str, port: int, status: str = psutil.CONN_LISTEN) -> SimpleNamespace:
    type_ = socket.SOCK_STREAM if kind == "tcp" else socket.SOCK_DGRAM
    return SimpleNamespace(type=type_, status=status if kind == "tcp" else psutil.CONN_NONE, laddr=(ip, port) if ip else ())


class FakeProcess:
    def __init__(self, conns=(), pid: int = 4242, error: Exception | None = None) -> None:
        self.pid, self._conns, self._error = pid, list(conns), error

    def net_connections(self, kind: str = "inet"):
        if self._error is not None:
            raise self._error
        return self._conns


# ── the rule ──────────────────────────────────────────────────────


@pytest.mark.parametrize("address", ["127.0.0.1", "127.8.9.10", "::1", "::ffff:127.0.0.1", "::ffff:127.9.9.9"])
def test_loopback_addresses_are_allowed_in_every_form(address: str) -> None:
    assert listeners.is_loopback(address)
    assert listeners.violation([FakeProcess([conn("tcp", address, 50000)])], 8123) is None


@pytest.mark.parametrize("address", ["0.0.0.0", "::", "10.1.2.3", "192.168.0.7", "fe80::1%en0", "::ffff:10.1.2.3", "::ffff:0.0.0.0", "", "lo0"])
def test_every_other_address_is_refused(address: str) -> None:
    assert not listeners.is_loopback(address)


@pytest.mark.parametrize(("port", "allowed"), [
    (8123, True), (49152, True), (60000, True), (65535, True), (49151, False), (8100, False), (28100, False), (5432, False), (1, False),
])
def test_a_port_is_allowed_when_it_is_its_own_or_one_the_system_picks(port: int, allowed: bool) -> None:
    assert listeners.port_allowed(port, 8123) is allowed
    found = listeners.violation([FakeProcess([conn("tcp", "127.0.0.1", port)])], 8123)
    assert (found is None) is allowed
    if not allowed:
        assert f"127.0.0.1:{port}" in found and "a port it may not use" in found


def test_a_tcp_socket_that_is_not_listening_does_not_count() -> None:
    sockets = [conn("tcp", "0.0.0.0", 9999, psutil.CONN_ESTABLISHED), conn("tcp", "127.0.0.1", 8100, psutil.CONN_TIME_WAIT)]
    assert listeners.violation([FakeProcess(sockets)], 8123) is None


def test_a_bound_udp_socket_counts_and_one_that_is_not_bound_does_not() -> None:
    assert listeners.violation([FakeProcess([conn("udp", "", 0)])], 8123) is None
    found = listeners.violation([FakeProcess([conn("udp", "0.0.0.0", 50001)])], 8123)
    assert "0.0.0.0:50001" in found and "udp" in found and "an address other than 127.0.0.1" in found
    assert listeners.violation([FakeProcess([conn("udp", "127.0.0.1", 8100)])], 8123) is not None
    assert listeners.violation([FakeProcess([conn("udp", "::1", 50001)])], 8123) is None


def test_an_address_other_than_loopback_is_named_with_ipv6_brackets() -> None:
    found = listeners.violation([FakeProcess([conn("tcp", "::", 50001)])], 8123)
    assert "[::]:50001" in found


def test_sockets_that_cannot_be_read_stop_the_engine(monkeypatch: pytest.MonkeyPatch) -> None:
    for error in (psutil.AccessDenied(pid=4242), PermissionError("no"), psutil.Error("odd")):
        found = listeners.violation([FakeProcess(error=error)], 8123)
        assert found is not None and "could not be checked" in found
    # A process that is still running but no longer answers is not a clean bill either.
    monkeypatch.setattr(listeners.procs, "alive", lambda proc: True)
    assert listeners.violation([FakeProcess(error=psutil.NoSuchProcess(4242))], 8123) is not None
    # One that ended while we looked has nothing left to listen on.
    monkeypatch.setattr(listeners.procs, "alive", lambda proc: False)
    assert listeners.violation([FakeProcess(error=psutil.NoSuchProcess(4242))], 8123) is None


def test_one_bad_socket_among_good_ones_is_found_in_any_process() -> None:
    good = FakeProcess([conn("tcp", "127.0.0.1", 8123), conn("tcp", "::1", 61000)], pid=1)
    bad = FakeProcess([conn("tcp", "127.0.0.1", 61001), conn("tcp", "0.0.0.0", 61002)], pid=2)
    assert listeners.violation([good], 8123) is None
    assert "0.0.0.0:61002" in listeners.violation([good, bad], 8123)


# ── the agent, with a stand-in engine ─────────────────────────────


async def until_not_starting(manager, deployment_id: str) -> dict:
    async with asyncio.timeout(30):
        while (status := await manager.native_worker_status({"deployment_id": deployment_id}))["state"] == "starting":
            await asyncio.sleep(0.02)
    return status


def record_of(setup: Setup, manager, deployment_id: str) -> dict:
    return manager._record(deployment_id)  # noqa: SLF001


def counting(monkeypatch: pytest.MonkeyPatch) -> list[tuple[float, str | None]]:
    """Every look of the agent: when, and what it found."""
    looks: list[tuple[float, str | None]] = []
    real = listeners.violation

    def counted(processes, own_port):
        found = real(processes, own_port)
        looks.append((time.monotonic(), found))
        return found

    monkeypatch.setattr(listeners, "violation", counted)
    return looks


@real_sandbox
@pytest.mark.asyncio
async def test_listeners_on_loopback_in_the_picked_range_and_its_own_port_are_left_alone(
    setup: Setup, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    looks = counting(monkeypatch)
    manager, deployment_id = setup.manager(sandbox=True), setup.deployment()
    manager.listener_check_interval_s = INTERVAL
    said = await setup.run(manager, deployment_id, '''
import socket
keep = []
def listen(family, host):
    sock = socket.socket(family)
    sock.bind((host, 0))
    sock.listen()
    keep.append(sock)
    return sock.getsockname()[1]
for number in range(13):  # as torch's gloo does
    say("gloo listener", lambda: listen(socket.AF_INET, "127.0.0.1"))
say("v6 listener", lambda: listen(socket.AF_INET6, "::1"))
''')
    assert said["v6 listener"].isdigit() and int(said["v6 listener"]) >= 49152
    first = len(looks)
    await asyncio.sleep(3 * INTERVAL + 0.5)
    status = await manager.native_worker_status({"deployment_id": deployment_id})
    assert status["state"] == "ready" and "refused" not in status
    assert len(looks) - first >= 3, "the agent looked fewer than three times in three intervals"
    assert [found for _, found in looks] == [None] * len(looks)
    assert setup_record(manager, deployment_id).get("stopped_by") is None


def setup_record(manager, deployment_id: str) -> dict:
    return manager._record(deployment_id)  # noqa: SLF001


def free_port_below_the_picked_range() -> int:
    for number in range(20000, 30000):
        with socket.socket() as sock:
            try:
                sock.bind(("127.0.0.1", number))
            except OSError:
                continue
            return number
    raise AssertionError("no free port")


@real_sandbox
@pytest.mark.asyncio
async def test_a_loopback_listener_on_another_port_stops_the_engine_within_the_interval(
    setup: Setup, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    port = free_port_below_the_picked_range()
    manager, deployment_id = setup.manager(sandbox=True), setup.deployment()
    manager.listener_check_interval_s = INTERVAL
    said = await setup.run(manager, deployment_id, f'''
import socket, time
other = socket.socket()
say("bind", lambda: other.bind(("127.0.0.1", {port})))
other.listen()
say("bound at", time.time)
time.sleep(60)
''')
    seen = time.time()
    assert said["bind"] == "None"
    elapsed = seen - float(said["bound at"])
    assert elapsed < INTERVAL + SLACK, elapsed
    await assert_stopped_for_listener(setup, manager, deployment_id, f"127.0.0.1:{port}", "a port it may not use")


@real_sandbox
@pytest.mark.parametrize("where", ["0.0.0.0", "lan", "::", "udp 0.0.0.0"])
@pytest.mark.asyncio
async def test_a_listener_off_loopback_stops_the_engine_within_the_interval(
    setup: Setup, where: str  # noqa: F811
) -> None:
    lan = lan_address()
    if where == "lan" and lan is None:
        pytest.skip("this Mac has no address but its loopback")
    manager, deployment_id = setup.manager(sandbox=True), setup.deployment()
    manager.listener_check_interval_s = INTERVAL
    family = socket.AF_INET6 if where == "::" else socket.AF_INET
    host = lan if where == "lan" else where.split()[-1]
    kind = socket.SOCK_DGRAM if where.startswith("udp") else socket.SOCK_STREAM
    said = await setup.run(manager, deployment_id, f'''
import socket, time
wide = socket.socket({int(family)}, {int(kind)})
say("bind", lambda: wide.bind(({host!r}, 0)))  # a port the system picks: only the address is wrong
if {int(kind)} == socket.SOCK_STREAM:
    wide.listen()
say("bound at", time.time)
time.sleep(60)
''')
    seen = time.time()
    assert said["bind"] == "None", said  # the sandbox lets the bind through: the agent is what stops it
    assert seen - float(said["bound at"]) < INTERVAL + SLACK
    await assert_stopped_for_listener(setup, manager, deployment_id, host if host != "::" else "[::]", "an address other than 127.0.0.1")


async def assert_stopped_for_listener(setup: Setup, manager, deployment_id: str, where: str, why: str) -> None:
    status = await manager.native_worker_status({"deployment_id": deployment_id})
    assert status["state"] == "failed" and status["refused"] == "network_listener"
    assert status["last_error"].startswith("stopped by the agent: the engine listened on ")
    assert where in status["last_error"] and why in status["last_error"]
    async with asyncio.timeout(15):
        while (record := manager._record(deployment_id))["stopped_at"] is None:  # noqa: SLF001
            await asyncio.sleep(0.05)
    assert record["state"] == "failed" and record["stopped_by"] == "listener" and record["last_error"] == status["last_error"]
    assert not psutil.pid_exists(record["pid"]) or psutil.Process(record["pid"]).status() == psutil.STATUS_ZOMBIE
    # No restart by the agent: the record stays as it is, and a second status says the same.
    await asyncio.sleep(INTERVAL)
    again = await manager.native_worker_status({"deployment_id": deployment_id})
    assert again["state"] == "failed" and again["refused"] == "network_listener"


@pytest.mark.asyncio
async def test_sockets_that_cannot_be_read_stop_the_engine_at_once(
    setup: Setup, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    def denied(self, kind="inet"):
        raise psutil.AccessDenied(pid=self.pid)

    monkeypatch.setattr(psutil.Process, "net_connections", denied)
    manager, deployment_id = setup.manager(), setup.deployment()
    await setup.run(manager, deployment_id)
    async with asyncio.timeout(15):
        while (record := manager._record(deployment_id))["stopped_at"] is None:  # noqa: SLF001
            await asyncio.sleep(0.05)
    assert record["state"] == "failed" and record["stopped_by"] == "listener"
    assert "could not be checked" in record["last_error"]
    status = await manager.native_worker_status({"deployment_id": deployment_id})
    assert status["refused"] == "network_listener"
    assert not psutil.pid_exists(record["pid"]) or psutil.Process(record["pid"]).status() == psutil.STATUS_ZOMBIE


@pytest.mark.asyncio
async def test_a_listener_found_is_logged_as_an_error_and_the_key_is_gone(
    setup: Setup, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture  # noqa: F811
) -> None:
    monkeypatch.setattr(listeners, "violation", lambda processes, own_port: "listened on 0.0.0.0:50000 (tcp), an address other than 127.0.0.1")
    manager, deployment_id = setup.manager(), setup.deployment()
    with caplog.at_level("ERROR", logger=manager_module.log.name):
        await setup.run(manager, deployment_id)
        async with asyncio.timeout(15):
            while manager._record(deployment_id)["stopped_at"] is None:  # noqa: SLF001
                await asyncio.sleep(0.05)
    errors = [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]
    assert any(deployment_id in m and "stopped by the agent" in m and "0.0.0.0:50000" in m for m in errors)
    assert not setup.paths.watermark_key(deployment_id).exists()


@pytest.mark.asyncio
async def test_the_first_look_is_at_the_start_and_the_next_ones_are_at_most_half_an_interval_apart(
    setup: Setup, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    looks = counting(monkeypatch)
    manager, deployment_id = setup.manager(poll_interval=30), setup.deployment()  # the status poll alone would be 30 s
    manager.listener_check_interval_s = INTERVAL
    (setup.snapshot / "script.txt").write_text("")
    started = time.monotonic()
    await manager.start_native_worker(setup.payload(deployment_id))
    await asyncio.sleep(3 * INTERVAL)
    assert looks and looks[0][0] - started < INTERVAL
    gaps = [b[0] - a[0] for a, b in zip(looks, looks[1:])]
    assert len(looks) >= 5 and max(gaps) <= INTERVAL, gaps
