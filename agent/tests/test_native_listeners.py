"""An engine that listens off loopback, or on a port it may not use, is stopped by the agent."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import socket
import stat
import subprocess
import sys
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

import psutil
import pytest

from faden_agent.native import NativeError, listeners, manager as manager_module, proc as procs
from tests.test_native_worker_folders import (  # noqa: F401 - the fixture
    Setup, got_no_connection, lan_address, listening_peer, real_sandbox, setup,
)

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


def test_connections_on_loopback_are_fine_on_any_port_and_in_any_state() -> None:
    sockets = [conn("tcp", "127.0.0.1", 9999, psutil.CONN_ESTABLISHED), conn("tcp", "127.0.0.1", 8100, psutil.CONN_TIME_WAIT),
               conn("tcp", "::1", 8101, psutil.CONN_CLOSE_WAIT), conn("tcp", "127.0.0.1", 8102, psutil.CONN_SYN_RECV),
               conn("tcp", "", 0, psutil.CONN_ESTABLISHED)]
    assert listeners.violation([FakeProcess(sockets)], 8123) is None


@pytest.mark.parametrize("state", [psutil.CONN_ESTABLISHED, psutil.CONN_SYN_RECV, psutil.CONN_CLOSE_WAIT, psutil.CONN_NONE,
                                   psutil.CONN_TIME_WAIT])
def test_a_connection_or_bound_socket_off_loopback_stops_the_engine_in_any_state(state: str) -> None:
    found = listeners.violation([FakeProcess([conn("tcp", "192.168.7.7", 50001, state)])], 8123)
    assert found == "had a connection on 192.168.7.7:50001 (tcp), an address other than 127.0.0.1"
    # A listener keeps its own wording.
    assert listeners.violation([FakeProcess([conn("tcp", "0.0.0.0", 50001)])], 8123).startswith("listened on 0.0.0.0:50001")


def test_the_finder_reports_a_connection_off_loopback_and_leaves_loopback_connections_alone() -> None:
    lan = Other(5000, conns=[conn("tcp", "192.168.7.7", 50001, psutil.CONN_ESTABLISHED)])
    quiet = Other(5001, conns=[conn("tcp", "127.0.0.1", 50002, psutil.CONN_ESTABLISHED), conn("tcp", "::1", 8100, psutil.CONN_ESTABLISHED)])
    found = find([lan, quiet])
    assert [o.pid for o in found] == [5000] and found[0].connection
    assert "had a connection on 192.168.7.7:50001 (tcp)" in found[0].describe()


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


# ── every other process of the service account ────────────────────

ME = os.getuid()
GROUP = os.getpgrp()


class Other:
    """A process as the finder sees it, with nothing real behind it."""

    def __init__(self, pid: int, *, conns=(), uid: int = ME, created: float = 1000.0, name: str = "nc",
                 exe: str = "/usr/bin/nc", error: Exception | None = None, running: bool = True) -> None:
        self.pid, self._conns, self._uid, self._created = pid, list(conns), uid, created
        self._name, self._exe, self._error, self.running = name, exe, error, running
        self.killed = False

    def uids(self):
        return SimpleNamespace(real=self._uid)

    def create_time(self) -> float:
        return self._created

    def name(self) -> str:
        return self._name

    def exe(self) -> str:
        if self._exe is None:
            raise psutil.AccessDenied(pid=self.pid)
        return self._exe

    def status(self) -> str:
        return psutil.STATUS_RUNNING

    def is_running(self) -> bool:
        return self.running

    def net_connections(self, kind: str = "inet"):
        if self._error is not None:
            raise self._error
        return self._conns


def find(others, *, families=(), ports=(8123,), group_of=lambda pid: 77777) -> list[listeners.Outside]:
    return listeners.outside_families(ME, set(families), set(ports), processes=lambda: others, own_group=GROUP, me=1,
                                      pgid=group_of)


def test_a_detached_process_off_loopback_is_found_with_its_name_and_path() -> None:
    found = find([Other(5000, conns=[conn("tcp", "0.0.0.0", 5000)])])
    assert [(o.pid, o.name, o.exe, o.kind, o.address, o.port) for o in found] == [(5000, "nc", "/usr/bin/nc", "tcp", "0.0.0.0", 5000)]
    assert found[0].describe() == "process 5000 (nc, /usr/bin/nc) listened on 0.0.0.0:5000 (tcp), an address other than 127.0.0.1"


def test_a_name_or_path_that_cannot_be_read_is_unknown() -> None:
    found = find([Other(5000, conns=[conn("udp", "::", 5000)], exe=None)])
    assert found[0].exe == "unknown" and "(nc, unknown)" in found[0].describe() and "[::]:5000" in found[0].describe()


def test_daemons_with_no_internet_sockets_cause_nothing() -> None:
    daemons = [Other(pid, conns=[], name=name) for pid, name in ((300, "distnoted"), (301, "cfprefsd"), (302, "lsd"), (303, "secd"))]
    assert find(daemons) == []


def test_a_process_outside_every_family_may_hold_no_listener_loopback_included() -> None:
    for sock in (conn("tcp", "127.0.0.1", 55555), conn("tcp", "::1", 61000), conn("tcp", "127.0.0.1", 8123),
                 conn("tcp", "127.0.0.1", 8222), conn("tcp", "127.0.0.1", 8100), conn("udp", "127.0.0.1", 55556),
                 conn("udp", "::1", 8123)):
        found = find([Other(5000, conns=[sock])], ports=(8123, 8222))
        assert [o.pid for o in found] == [5000] and not found[0].connection, sock
        assert "listener" in found[0].describe() and found[0].where in found[0].describe()


def test_a_process_outside_every_family_may_hold_connections_on_loopback_in_any_state_and_on_any_port() -> None:
    sockets = [conn("tcp", "127.0.0.1", 55555, psutil.CONN_ESTABLISHED), conn("tcp", "::1", 8123, psutil.CONN_ESTABLISHED),
               conn("tcp", "127.0.0.1", 61000, psutil.CONN_TIME_WAIT), conn("tcp", "127.0.0.1", 8100, psutil.CONN_CLOSE_WAIT),
               conn("udp", "", 0)]
    assert find([Other(5000, conns=sockets)]) == []


def test_a_listener_on_loopback_in_the_picked_range_or_on_an_engines_own_port_is_still_fine_inside_its_family() -> None:
    sockets = [conn("tcp", "127.0.0.1", 55555), conn("tcp", "::1", 61000), conn("tcp", "127.0.0.1", 8123)]
    process = Other(5003, conns=sockets)
    assert find([process], families={5003}) == []  # the family is not the finder's business
    assert listeners.violation([FakeProcess(sockets)], 8123) is None  # and its own rule lets these through
    assert len(find([process])) == 1  # the same process outside the family is found


def test_the_agents_own_group_and_the_agent_and_other_users_and_engine_families_are_never_looked_at() -> None:
    wide = [conn("tcp", "0.0.0.0", 5000)]
    never = Other(5001, error=AssertionError("its sockets must not be read"))
    others = [Other(5000, conns=wide), Other(5002, conns=wide, uid=ME + 1), Other(5003, conns=wide), Other(1, conns=wide),
              Other(5004, conns=wide)]
    found = find(others + [never], families={5003}, group_of=lambda pid: GROUP if pid in (5000, 5001) else 77777)
    assert [o.pid for o in found] == [5004]


def test_sockets_that_cannot_be_read_are_reported_for_a_process_that_is_running() -> None:
    found = find([Other(5000, error=psutil.AccessDenied(pid=5000)), Other(5001, error=psutil.NoSuchProcess(5001), running=False)])
    assert [o.pid for o in found] == [5000] and found[0].unreadable and "could not be read" in found[0].describe()


def test_a_normal_user_run_does_not_use_the_finder() -> None:
    assert listeners.runs_as_service_account() is False  # this run is not the service account


def entry(pid: int = 5000, **kw) -> listeners.Outside:
    return listeners.Outside(pid, 1000.0, "nc", "/usr/bin/nc", "tcp", "0.0.0.0", 5000, **kw)


def ending(process: Other, found: listeners.Outside, **kw) -> tuple[str, list[int]]:
    sent: list[int] = []

    def kill(proc) -> None:
        sent.append(proc.pid)

    result = listeners.end_outside(found, ME, lookup=lambda pid: process, kill=kill, own_group=GROUP, me=1,
                                   pgid=kw.get("pgid", lambda pid: 77777))
    return result, sent


def test_the_kill_is_sent_only_for_a_verified_outside_process() -> None:
    assert ending(Other(5000), entry()) == ("sent", [5000])


@pytest.mark.parametrize(("process", "found", "options"), [
    (Other(5000), entry(), {"pgid": lambda pid: GROUP}),
    (Other(5000, created=2000.0), entry(), {}),
    (Other(5000, uid=ME + 1), entry(), {}),
    (Other(5000), entry(unreadable="AccessDenied"), {}),
    (Other(1), entry(1), {}),
])
def test_the_kill_is_never_sent_for_the_agents_group_a_changed_pid_another_user_unreadable_or_pid_1(
    process: Other, found: listeners.Outside, options: dict
) -> None:
    result, sent = ending(process, found, **options)
    assert sent == [] and result.startswith("not sent")


def test_a_process_that_is_gone_is_not_killed() -> None:
    def lookup(pid: int):
        raise psutil.NoSuchProcess(pid)

    sent: list[int] = []
    assert listeners.end_outside(entry(), ME, lookup=lookup, kill=lambda p: sent.append(p.pid), own_group=GROUP, me=1) == "not sent: already gone"
    assert sent == []


class Account:
    """What the manager asks of the account's other processes, with fakes in place of the real ones.

    *only_idle*: the process is there only after an engine has a record and while none is live.
    *clears*: ending it removes it. *script*: what the next scans return, one list each, before *found* applies.
    """

    def __init__(self, manager, found: list[listeners.Outside] | None = None, gone: bool = True, *,
                 only_idle: bool = False, clears: bool = False, script: list[list[listeners.Outside]] | None = None) -> None:
        self.found, self.gone, self.scans, self.ends = list(found or []), gone, 0, []
        self.only_idle, self.clears, self.script, self.manager, self.times = only_idle, clears, list(script or []), manager, []
        manager._outside_finder = self.finder
        manager._outside_end = self.end
        manager._outside_still = lambda e: not self.gone
        self.again_calls: list[listeners.Outside] = []
        self.again = lambda entry: [entry]  # the process is looked at again: it is as it was
        manager._outside_again = lambda entry, uid, families, ports: (self.again_calls.append(entry), self.again(entry))[1]
        manager._start_idle_look = lambda: None  # the tests that want the manager-level look run it themselves

    def finder(self, uid, families, ports):
        assert uid == ME
        self.scans += 1
        self.times.append(time.monotonic())
        if self.script:
            return list(self.script.pop(0))
        if self.only_idle and (self.manager._live_records() or not self.manager._records()):  # noqa: SLF001
            return []  # nothing before the engine has a record (the start's own look), nothing while it lives
        return list(self.found)

    def end(self, found, uid):
        self.ends.append(found.pid)
        if self.clears:
            self.found = [f for f in self.found if f.pid != found.pid]
        return "sent"


@pytest.mark.asyncio
async def test_the_engines_are_stopped_with_the_process_named_and_it_is_ended(
    setup: Setup, caplog: pytest.LogCaptureFixture  # noqa: F811
) -> None:
    manager, deployment_id = setup.manager(outside_check=True), setup.deployment()
    account = Account(manager, clears=True)
    await setup.run(manager, deployment_id)
    account.found = [entry()]
    with caplog.at_level(logging.ERROR, logger=manager_module.log.name):
        async with asyncio.timeout(15):
            while (record := manager._record(deployment_id))["stopped_at"] is None:  # noqa: SLF001
                await asyncio.sleep(0.05)
    reason = record["last_error"]
    assert record["state"] == "failed" and record["stopped_by"] == "listener"
    for part in ("pid" if False else "process 5000", "nc", "/usr/bin/nc", "0.0.0.0:5000", "kill: sent", "another process of this account"):
        assert part in reason, part
    assert account.ends == [5000]
    status = await manager.native_worker_status({"deployment_id": deployment_id})
    assert status["refused"] == "network_listener" and status["last_error"] == reason
    assert status["outside_process"]["pid"] == 5000 and status["outside_process"]["kill"] == "sent"
    assert record["outside_process"]["kill"] == "sent" and record["outside_process"]["exe"] == "/usr/bin/nc"
    assert any("Outside process 5000 (nc, /usr/bin/nc)" in r.getMessage() and "kill sent" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
@pytest.mark.parametrize(("gone", "said"), [(True, "ended"), (False, "still running")])
async def test_the_next_pass_records_whether_the_ended_process_is_gone(setup: Setup, gone: bool, said: str) -> None:  # noqa: F811
    manager, deployment_id = setup.manager(outside_check=True), setup.deployment()
    account = Account(manager, gone=gone, clears=gone)
    await setup.run(manager, deployment_id)
    account.found = [entry()]
    async with asyncio.timeout(15):
        while (record := manager._record(deployment_id))["stopped_at"] is None:  # noqa: SLF001
            await asyncio.sleep(0.05)
    assert record["outside_process"]["afterwards"] is None
    manager._outside_confirm()  # noqa: SLF001 - what the next pass does first
    after = manager._record(deployment_id)["outside_process"]  # noqa: SLF001
    assert after["kill"] == "sent" and after["afterwards"] == said
    # Starts stay refused while it is still running (the finder still lists it), and are allowed once it is gone.
    if not gone:
        with pytest.raises(NativeError, match="End that process"):
            await manager.start_native_worker(setup.payload(deployment_id, generation=2))
    else:
        account.found = []
        (setup.snapshot / "script.txt").write_text("")
        assert (await manager.start_native_worker(setup.payload(deployment_id, generation=2)))["ok"] is True


@pytest.mark.asyncio
async def test_a_start_is_refused_while_a_listener_outside_exists_and_allowed_once_it_is_gone(setup: Setup) -> None:  # noqa: F811
    manager, deployment_id = setup.manager(outside_check=True), setup.deployment()
    account = Account(manager, [entry()], gone=False)
    (setup.snapshot / "script.txt").write_text("")
    with pytest.raises(NativeError) as refused:
        await manager.start_native_worker(setup.payload(deployment_id))
    assert refused.value.error_code == "network_listener"
    text = str(refused.value)
    for part in ("process 5000", "nc", "/usr/bin/nc", "0.0.0.0:5000", "End that process before starting the deployment again"):
        assert part in text, part
    assert not setup.paths.worker_record(deployment_id).exists()
    account.found = []
    assert (await manager.start_native_worker(setup.payload(deployment_id)))["ok"] is True


@pytest.mark.asyncio
async def test_a_start_goes_ahead_when_the_process_it_ended_is_gone(setup: Setup) -> None:  # noqa: F811
    manager, deployment_id = setup.manager(outside_check=True), setup.deployment()
    account = Account(manager, [entry()], gone=True)

    def end(found, uid):
        account.found = []  # ending it removes it from the account's listeners
        account.ends.append(found.pid)
        return "sent"

    manager._outside_end = end
    (setup.snapshot / "script.txt").write_text("")
    assert (await manager.start_native_worker(setup.payload(deployment_id)))["ok"] is True
    assert account.ends == [5000]


@pytest.mark.asyncio
async def test_a_start_is_refused_for_a_process_whose_sockets_cannot_be_read_and_it_is_not_ended(setup: Setup) -> None:  # noqa: F811
    manager, deployment_id = setup.manager(outside_check=True), setup.deployment()
    unreadable = listeners.Outside(5000, 1000.0, "x", "unknown", unreadable="AccessDenied")
    Account(manager, [unreadable], gone=False)
    manager._outside_end = lambda found, uid: listeners.end_outside(found, uid, lookup=lambda pid: pytest.fail("looked up"))  # noqa: SLF001
    with pytest.raises(NativeError, match="could not be read"):
        await manager.start_native_worker(setup.payload(deployment_id))


@pytest.mark.asyncio
async def test_a_normal_user_run_never_calls_the_finder(setup: Setup) -> None:  # noqa: F811
    manager, deployment_id = setup.manager(), setup.deployment()
    assert manager._outside_check is False  # noqa: SLF001
    calls: list[int] = []
    manager._outside_finder = lambda *a, **k: calls.append(1) or []
    manager.listener_check_interval_s = INTERVAL
    await setup.run(manager, deployment_id)
    await asyncio.sleep(2 * INTERVAL)
    assert (await manager.native_worker_status({"deployment_id": deployment_id}))["state"] == "ready"
    assert calls == []


# ── the look after every stop, at the start, and while the account is not quiet ──


async def settle(manager) -> None:
    """Let the manager's own tasks end (they sleep for half an interval at most)."""
    task = manager._idle_task  # noqa: SLF001
    if task is not None:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


def outside_errors(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR and "Outside process" in r.getMessage()]


def recorded(manager, deployment_id: str) -> dict:
    return manager._record(deployment_id)  # noqa: SLF001


@pytest.mark.asyncio
async def test_a_pass_runs_after_a_normal_stop_and_records_what_it_ended(setup: Setup, caplog: pytest.LogCaptureFixture) -> None:  # noqa: F811
    manager, deployment_id = setup.manager(outside_check=True), setup.deployment()
    manager.listener_check_interval_s = 1000.0
    account = Account(manager, [entry()], only_idle=True, clears=True)
    await setup.run(manager, deployment_id)
    assert account.ends == []
    with caplog.at_level(logging.ERROR, logger=manager_module.log.name):
        assert (await manager.stop_native_worker({"deployment_id": deployment_id, "grace_s": 0.5}))["stopped"] is True
    await settle(manager)
    record = recorded(manager, deployment_id)
    assert account.ends == [5000]
    assert record["state"] == "stopped" and record["outside_process"]["pid"] == 5000 and record["outside_process"]["kill"] == "sent"
    assert any("Outside process 5000" in m and "kill sent" in m for m in outside_errors(caplog))
    assert manager._leftover is None  # noqa: SLF001


@pytest.mark.asyncio
async def test_a_pass_runs_after_the_watcher_sees_the_engine_exit(setup: Setup) -> None:  # noqa: F811
    manager, deployment_id = setup.manager(outside_check=True), setup.deployment()
    manager.listener_check_interval_s = 1000.0
    account = Account(manager, [entry()], only_idle=True, clears=True)
    await setup.run(manager, deployment_id, "sys.exit(3)")
    async with asyncio.timeout(15):
        while not (recorded(manager, deployment_id).get("outside_process")):
            await asyncio.sleep(0.05)
    await settle(manager)
    record = recorded(manager, deployment_id)
    assert record["state"] == "failed" and record["exit_code"] == 3 and record.get("stopped_by") is None
    assert account.ends == [5000] and record["outside_process"]["kill"] == "sent"


@pytest.mark.asyncio
async def test_a_pass_runs_after_a_listener_stop_and_both_are_recorded(setup: Setup) -> None:  # noqa: F811
    manager, deployment_id = setup.manager(outside_check=True), setup.deployment()
    manager.listener_check_interval_s = 1.0
    account = Account(manager, [entry()], only_idle=True, clears=True)
    await setup.run(manager, deployment_id, '''
import socket, time
keep = socket.socket()
keep.bind(("0.0.0.0", 0))
keep.listen()
time.sleep(60)
''')
    async with asyncio.timeout(15):
        while not (recorded(manager, deployment_id).get("outside_process")):
            await asyncio.sleep(0.05)
    await settle(manager)
    record = recorded(manager, deployment_id)
    assert record["stopped_by"] == "listener" and "0.0.0.0" in record["last_error"]
    assert account.ends == [5000] and record["outside_process"]["pid"] == 5000


@pytest.mark.asyncio
async def test_a_pass_runs_after_a_start_that_failed_and_was_rolled_back(
    setup: Setup, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    monkeypatch.setattr(manager_module.workers, "supports_watermark", lambda engines: True)
    manager, deployment_id = setup.manager(outside_check=True), setup.deployment()
    account = Account(manager, [entry()], only_idle=True, clears=True)
    (setup.snapshot / "script.txt").write_text("")

    def broken(*args, **kwargs):
        raise RuntimeError("the start went wrong")

    manager._watch = broken  # noqa: SLF001
    payload = setup.payload(deployment_id, watermark_config={
        "algorithm": "gumbel", "context_width": 4, "enforce": True, "key": 4242, "key_version": 2})
    # The gate before the start finds nothing; what is there afterwards is found by the pass after the rollback.
    account.script = [[]]
    account.only_idle = False
    with pytest.raises(RuntimeError, match="the start went wrong"):
        await manager.start_native_worker(payload)
    await settle(manager)
    assert account.scans == 3 and account.ends == [5000]  # the start's own look, then the pass after the rollback (two looks)


@pytest.mark.asyncio
async def test_repeat_until_clean_catches_a_process_forked_after_the_first_look(setup: Setup, caplog: pytest.LogCaptureFixture) -> None:  # noqa: F811
    manager, deployment_id = setup.manager(outside_check=True), setup.deployment()
    manager.outside_wait_s = 0.01
    manager.listener_check_interval_s = 1000.0
    account = Account(manager, only_idle=True, clears=True)
    await setup.run(manager, deployment_id)
    account.script = [[entry(5000)], [entry(5001)], []]
    before = account.scans
    with caplog.at_level(logging.ERROR, logger=manager_module.log.name):
        await manager.stop_native_worker({"deployment_id": deployment_id, "grace_s": 0.5})
    assert account.scans - before == 3 and account.ends == [5000, 5001]
    assert manager._leftover is None and manager.capabilities()["native_outside_listener"] is None  # noqa: SLF001
    assert recorded(manager, deployment_id)["outside_process"]["pid"] == 5001
    await settle(manager)


@pytest.mark.asyncio
async def test_a_process_that_never_goes_is_logged_recorded_shown_and_starts_stay_refused(
    setup: Setup, caplog: pytest.LogCaptureFixture  # noqa: F811
) -> None:
    seen: list[dict] = []
    manager, deployment_id = setup.manager(outside_check=True, on_capabilities=seen.append), setup.deployment()
    manager.outside_wait_s = 0.01
    manager.listener_check_interval_s = 1000.0
    account = Account(manager, gone=False, only_idle=True)
    await setup.run(manager, deployment_id)
    account.found = [entry()]
    before = account.scans
    with caplog.at_level(logging.ERROR, logger=manager_module.log.name):
        await manager.stop_native_worker({"deployment_id": deployment_id, "grace_s": 0.5})
    assert account.scans - before == 3 and account.ends == [5000, 5000, 5000]  # bounded: three looks, no more
    await settle(manager)
    assert any("was still there after 3 looks" in m for m in outside_errors(caplog))
    assert "process 5000" in manager._leftover  # noqa: SLF001
    assert "process 5000" in manager.capabilities()["native_outside_listener"]
    assert "process 5000" in seen[-1]["native_outside_listener"]
    assert recorded(manager, deployment_id)["outside_process"]["pid"] == 5000
    with pytest.raises(NativeError, match="End that process") as refused:
        await manager.start_native_worker(setup.payload(deployment_id, generation=2))
    assert refused.value.error_code == "network_listener"


@pytest.mark.asyncio
async def test_the_pass_at_the_agents_start_without_a_live_engine_logs_and_keeps_what_was_found(
    setup: Setup, caplog: pytest.LogCaptureFixture  # noqa: F811
) -> None:
    manager = setup.manager(outside_check=True)
    manager.outside_wait_s = 0.01
    manager.listener_check_interval_s = 1000.0
    account = Account(manager, [entry()], gone=False)
    with caplog.at_level(logging.ERROR, logger=manager_module.log.name):
        assert await manager.reconcile() == {"adopted": [], "failed": []}
    await settle(manager)
    assert account.ends[:3] == [5000] * 3
    assert "process 5000" in manager.capabilities()["native_outside_listener"]
    assert any("was still there" in m for m in outside_errors(caplog))
    with pytest.raises(NativeError, match="End that process"):
        await manager.start_native_worker(setup.payload("anything"))


@pytest.mark.asyncio
async def test_the_pass_at_the_agents_start_stops_an_adopted_engine(setup: Setup) -> None:  # noqa: F811
    first, deployment_id = setup.manager(), setup.deployment()
    await setup.run(first, deployment_id)
    await first.close()  # the engine keeps running, as when the agent restarts
    second = setup.manager(outside_check=True)
    second.outside_wait_s = 0.01
    second.listener_check_interval_s = 1000.0
    account = Account(second, [entry()], clears=True)
    assert (await second.reconcile())["adopted"] == [deployment_id]
    await settle(second)
    record = recorded(second, deployment_id)
    assert account.ends == [5000] and record["state"] == "failed" and record["stopped_by"] == "listener"
    assert record["outside_process"]["pid"] == 5000
    await second.close()


@pytest.mark.asyncio
async def test_a_clean_account_at_the_agents_start_does_nothing(setup: Setup) -> None:  # noqa: F811
    manager = setup.manager(outside_check=True)
    account = Account(manager)
    await manager.reconcile()
    await settle(manager)
    assert account.scans >= 1 and account.ends == [] and manager.capabilities()["native_outside_listener"] is None


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    async def sleep(self, seconds: float) -> None:
        self.now += seconds
        await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_the_manager_keeps_looking_while_a_leftover_lives_even_past_ten_minutes_and_stops_when_only_daemons_are_left(
    setup: Setup  # noqa: F811
) -> None:
    manager = setup.manager(outside_check=True)
    clock = Clock()
    account = Account(manager)
    manager._sleep = clock.sleep  # noqa: SLF001
    manager._others_alive = lambda uid: clock.now < 3 * 3600  # noqa: SLF001 - after that only the daemons are left
    await asyncio.wait_for(manager._idle_look(), 60)  # noqa: SLF001
    assert clock.now >= 3 * 3600 > 600, "it stopped before the leftover was gone"
    assert account.scans >= 3 * 3600 / (manager.listener_check_interval_s / 2) - 1
    looks = len(account.times)
    await asyncio.wait_for(manager._idle_look(), 60)  # noqa: SLF001 - with only daemons left it looks no more
    assert len(account.times) == looks


@pytest.mark.asyncio
async def test_the_manager_does_not_look_while_an_engine_is_live_and_never_as_a_normal_user(setup: Setup) -> None:  # noqa: F811
    manager, deployment_id = setup.manager(outside_check=True), setup.deployment()
    manager.listener_check_interval_s = 1000.0
    account = Account(manager)
    await setup.run(manager, deployment_id)
    base = account.scans
    clock = Clock()
    manager._sleep = clock.sleep  # noqa: SLF001
    state = {"n": 0}

    def alive(uid):
        state["n"] += 1
        return state["n"] < 5

    manager._others_alive = alive  # noqa: SLF001
    await asyncio.wait_for(manager._idle_look(), 10)  # noqa: SLF001
    assert account.scans == base
    # A development run as a normal user never starts one.
    user = setup.manager()
    assert user._outside_check is False  # noqa: SLF001
    user._start_idle_look()  # noqa: SLF001
    assert user._idle_task is None  # noqa: SLF001


def test_the_four_daemons_are_told_by_their_exact_path() -> None:
    daemons = [Other(10 + n, exe=path) for n, path in enumerate(sorted(listeners.SYSTEM_DAEMONS))]
    assert len(daemons) == 4
    kw = {"own_group": GROUP, "me": 1, "pgid": lambda pid: 77777}
    assert listeners.others_alive(ME, processes=lambda: daemons, **kw) is False
    named_alike = Other(20, name="distnoted", exe="/tmp/distnoted")
    assert listeners.others_alive(ME, processes=lambda: [*daemons, named_alike], **kw) is True
    assert listeners.others_alive(ME, processes=lambda: [*daemons, Other(21, exe=None)], **kw) is True  # path unreadable
    assert listeners.others_alive(ME, processes=lambda: [*daemons, Other(22, uid=ME + 1)], **kw) is False
    assert listeners.others_alive(ME, processes=lambda: [*daemons, Other(23, running=False)], **kw) is False
    assert listeners.others_alive(ME, processes=lambda: [Other(24)], **{**kw, "pgid": lambda pid: GROUP}) is False  # the agent's group
    assert listeners.others_alive(ME, processes=lambda: [Other(25)], **kw) is True


# ── the four macOS daemons: connections are not checked, listeners are ──

LAN = "10.88.10.39"


def lan(status: str = psutil.CONN_ESTABLISHED):
    return conn("tcp", LAN, 51000, status)


def daemon(path: str = "/usr/libexec/secd", **kw) -> Other:
    return Other(300, name=path.rsplit("/", 1)[-1], exe=path, **kw)


def test_a_daemon_with_a_connection_on_a_lan_address_is_not_reported_and_nothing_is_ended() -> None:
    process = daemon(conns=[lan(), lan(psutil.CONN_CLOSE_WAIT), conn("tcp", "10.88.10.39", 51001, psutil.CONN_TIME_WAIT)])
    assert find([process]) == []


@pytest.mark.parametrize("path", sorted(listeners.SYSTEM_DAEMONS))
def test_each_of_the_four_daemons_is_told_by_its_path(path: str) -> None:
    assert find([daemon(path, conns=[lan()])]) == []


@pytest.mark.parametrize("sock", [conn("tcp", "0.0.0.0", 5000), conn("tcp", LAN, 5000), conn("udp", LAN, 5353), conn("udp", "0.0.0.0", 5353)])
def test_a_daemon_that_listens_off_loopback_is_reported_and_ended(sock) -> None:
    process = daemon(conns=[lan(), sock])
    found = find([process])
    assert [o.pid for o in found] == [300] and not found[0].connection
    assert ending(process, found[0]) == ("sent", [300])


@pytest.mark.parametrize("port", [8100, 55555, 8123])
def test_a_daemon_that_listens_on_loopback_is_reported(port: int) -> None:
    found = find([daemon(conns=[conn("tcp", "127.0.0.1", port)])])
    assert len(found) == 1 and not found[0].connection
    assert find([daemon(conns=[conn("tcp", "127.0.0.1", port, psutil.CONN_ESTABLISHED)])]) == []


def test_the_unreadable_sockets_of_a_daemon_are_reported_and_not_ended() -> None:
    process = daemon(error=psutil.AccessDenied(pid=300))
    found = find([process])
    assert len(found) == 1 and found[0].unreadable
    assert ending(process, found[0])[1] == []


@pytest.mark.parametrize("exe", ["/private/tmp/x/secd", "/tmp/distnoted", "/usr/local/bin/lsd"])
def test_a_process_named_like_a_daemon_with_another_program_path_is_reported(exe: str) -> None:
    other = Other(300, name="secd", exe=exe, conns=[lan()])
    other.cmdline = lambda: ["/usr/libexec/secd"]  # type: ignore[attr-defined]  # an argument list says nothing
    found = find([other])
    assert len(found) == 1 and found[0].connection and found[0].exe == exe


def test_a_process_whose_program_path_cannot_be_read_is_reported_with_a_connection() -> None:
    found = find([Other(300, name="secd", exe=None, conns=[lan()])])
    assert len(found) == 1 and found[0].exe == "unknown"


@pytest.mark.skipif(sys.platform != "darwin", reason="the system flag exists on macOS")
@pytest.mark.parametrize("path", sorted(listeners.SYSTEM_DAEMONS))
def test_the_four_daemons_sit_at_paths_the_system_protects(path: str) -> None:
    assert os.stat(path).st_flags & getattr(stat, "SF_RESTRICTED", 0x00080000)  # older Pythons lack the name


def gaps(times: list[float]) -> list[float]:
    return [b - a for a, b in zip(times, times[1:])]


@pytest.mark.asyncio
async def test_the_longest_gap_between_two_looks_of_the_engine_watcher_is_at_most_two_seconds(
    setup: Setup, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    assert listeners.CHECK_INTERVAL_S == 2.0
    looks = counting(monkeypatch)
    manager, deployment_id = setup.manager(poll_interval=30), setup.deployment()
    assert manager.listener_check_interval_s == 2.0
    await setup.run(manager, deployment_id)
    async with asyncio.timeout(30):
        while len(looks) < 12:
            await asyncio.sleep(0.1)
    between = gaps([t for t, _ in looks])
    print(f"engine watcher: {len(looks)} looks, largest gap {max(between):.3f} s")
    assert max(between) <= 2.0, between


@pytest.mark.asyncio
async def test_the_longest_gap_between_two_looks_of_the_manager_level_look_is_at_most_two_seconds(setup: Setup) -> None:  # noqa: F811
    manager = setup.manager(outside_check=True)
    assert manager.listener_check_interval_s == 2.0
    account = Account(manager)
    manager._others_alive = lambda uid: len(account.times) < 12  # noqa: SLF001
    await asyncio.wait_for(manager._idle_look(), 60)  # noqa: SLF001
    between = gaps(account.times)
    print(f"manager-level look: {len(account.times)} looks, largest gap {max(between):.3f} s")
    assert len(account.times) >= 10 and max(between) <= 2.0, between


HELPER = """
import os, socket, sys, time
sock = socket.socket()
sock.bind(("0.0.0.0", 0))
sock.listen()
with open(os.path.join(sys.argv[2], "helper.pid"), "w") as out:
    out.write(str(os.getpid()))
time.sleep(300)
"""


@real_sandbox
@pytest.mark.asyncio
async def test_a_helper_that_left_the_family_is_found_by_the_finder_and_ended(setup: Setup) -> None:  # noqa: F811
    token = f"faden-helper-{uuid.uuid4().hex}"
    manager, deployment_id = setup.manager(sandbox=True, poll_interval=0.5), setup.deployment()
    await setup.run(manager, deployment_id, f'''
import sys
tmp = os.environ["TMPDIR"].rstrip("/")
if os.fork() == 0:
    os.setsid()
    if os.fork() == 0:
        os.execv("/usr/bin/env", ["env", "-i", sys.executable, "-c", {HELPER!r}, {token!r}, tmp])
    os._exit(0)
''')
    helper_pid = created = None
    try:
        pid_file = setup.paths.tmp(deployment_id) / "helper.pid"
        async with asyncio.timeout(20):
            while not (pid_file.exists() and pid_file.read_text()):
                await asyncio.sleep(0.05)
        helper_pid = int(pid_file.read_text())
        helper = psutil.Process(helper_pid)
        created = helper.create_time()
        assert token in helper.cmdline() and not helper.environ().get(procs.MARKER_ENV)
        record = manager._record(deployment_id)  # noqa: SLF001
        family = procs.collect(record, manager._leader(record))  # noqa: SLF001
        assert helper_pid not in {p.pid for p in family}, "the record's own search finds it"
        # Read-only look at every process of this user; only the helper's entry goes on.
        everything = listeners.outside_families(os.getuid(), {p.pid for p in family}, {record["port"]})
        mine = [o for o in everything if o.pid == helper_pid]
        assert len(mine) == 1 and mine[0].address == "0.0.0.0" and mine[0].kind == "tcp" and token not in mine[0].describe()
        assert mine[0].name and mine[0].exe != "unknown"
        # The real end-and-stop, for that entry only.
        await manager._outside_act(mine)  # noqa: SLF001
        async with asyncio.timeout(20):
            while psutil.pid_exists(helper_pid) and psutil.Process(helper_pid).status() != psutil.STATUS_ZOMBIE:
                await asyncio.sleep(0.05)
        record = manager._record(deployment_id)  # noqa: SLF001
        assert record["state"] == "failed" and record["stopped_by"] == "listener" and record["stopped_at"] is not None
        assert f"process {helper_pid}" in record["last_error"] and "kill: sent" in record["last_error"]
        status = await manager.native_worker_status({"deployment_id": deployment_id})
        assert status["refused"] == "network_listener"
        manager._outside_confirm()  # noqa: SLF001
        assert manager._record(deployment_id)["outside_process"]["afterwards"] == "ended"  # noqa: SLF001
    finally:
        # Only the helper this test made, by the pid it wrote, while it is still that process.
        if helper_pid is not None and psutil.pid_exists(helper_pid):
            with contextlib.suppress(psutil.Error):
                proc = psutil.Process(helper_pid)
                if abs(proc.create_time() - created) < 0.05 and token in proc.cmdline():
                    proc.kill()


# ── a helper that left the engine's family: the look after the stop, and every kind of socket ──


def detached(code: str, token: str) -> str:
    """The stand-in engine's script: it starts *code* detached (double fork, new session, empty environment)."""
    return f'''
import sys
tmp = os.environ["TMPDIR"].rstrip("/")
if os.fork() == 0:
    os.setsid()
    if os.fork() == 0:
        os.execv("/usr/bin/env", ["env", "-i", sys.executable, "-c", {code!r}, {token!r}, tmp])
    os._exit(0)
'''


async def helper_started(setup: Setup, deployment_id: str) -> tuple[int, float]:
    pid_file = setup.paths.tmp(deployment_id) / "helper.pid"
    async with asyncio.timeout(20):
        while not (pid_file.exists() and pid_file.read_text()):
            await asyncio.sleep(0.05)
    pid = int(pid_file.read_text())
    return pid, psutil.Process(pid).create_time()


def end_helper(pid: int | None, created: float | None, token: str) -> None:
    """Only the helper this test made, by the pid it wrote, while it is still that process."""
    if pid is not None and psutil.pid_exists(pid):
        with contextlib.suppress(psutil.Error):
            proc = psutil.Process(pid)
            if abs(proc.create_time() - created) < 0.05 and token in proc.cmdline():
                proc.kill()


def only_pid(pid: int):
    """The real finder (read-only), its results reduced to one pid: nothing else of this user is ever passed on."""
    def finder(uid, families, ports):
        return [o for o in listeners.outside_families(uid, families, ports) if o.pid == pid]
    return finder


async def gone(pid: int) -> None:
    async with asyncio.timeout(20):
        while psutil.pid_exists(pid) and psutil.Process(pid).status() != psutil.STATUS_ZOMBIE:
            await asyncio.sleep(0.05)


@real_sandbox
@pytest.mark.asyncio
async def test_the_pass_after_a_normal_stop_ends_a_helper_that_the_stop_leaves_running(setup: Setup) -> None:  # noqa: F811
    token = f"faden-helper-{uuid.uuid4().hex}"
    manager, deployment_id = setup.manager(sandbox=True, poll_interval=0.5), setup.deployment()
    await setup.run(manager, deployment_id, detached(HELPER, token))
    helper_pid = created = None
    try:
        helper_pid, created = await helper_started(setup, deployment_id)
        record = manager._record(deployment_id)  # noqa: SLF001
        engine = [p.pid for p in procs.collect(record, manager._leader(record))]  # noqa: SLF001
        assert helper_pid not in engine
        # The normal stop (the look at the account is off for it): the engine's processes go, the helper stays.
        assert (await manager.stop_native_worker({"deployment_id": deployment_id, "grace_s": 0.5}))["stopped"] is True
        async with asyncio.timeout(10):
            while any(psutil.pid_exists(p) and psutil.Process(p).status() != psutil.STATUS_ZOMBIE for p in engine):
                await asyncio.sleep(0.05)
        assert psutil.pid_exists(helper_pid) and psutil.Process(helper_pid).status() != psutil.STATUS_ZOMBIE
        # The pass the manager runs right after a stop, with the finder's results reduced to the helper's pid.
        manager._outside_check = True  # noqa: SLF001
        manager._outside_finder = only_pid(helper_pid)  # noqa: SLF001
        manager._start_idle_look = lambda: None  # noqa: SLF001
        await manager._look_after_stop(deployment_id)  # noqa: SLF001
        await gone(helper_pid)
        record = manager._record(deployment_id)  # noqa: SLF001
        assert record["state"] == "stopped"
        assert record["outside_process"]["pid"] == helper_pid and record["outside_process"]["kill"] == "sent"
        assert record["outside_process"]["address"].startswith("0.0.0.0:")
        manager._outside_confirm()  # noqa: SLF001
        assert manager._record(deployment_id)["outside_process"]["afterwards"] == "ended"  # noqa: SLF001
        assert manager._leftover is None  # noqa: SLF001
    finally:
        end_helper(helper_pid, created, token)


BINDS = """
import os, socket, sys, time
lan = {LAN!r}
results = []
keep = []
for family, host in [(socket.AF_INET, "0.0.0.0"), (socket.AF_INET6, "::"), (socket.AF_INET, lan)]:
    if host is None:
        continue
    try:
        sock = socket.socket(family)
        sock.bind((host, 0))
        sock.listen()
        keep.append(sock)
        results.append(f"{host} listening")
    except OSError as exc:
        results.append(f"{host} refused: {exc.strerror}")
with open(os.path.join(sys.argv[2], "binds.txt"), "w") as out:
    out.write("\\n".join(results))
with open(os.path.join(sys.argv[2], "helper.pid"), "w") as out:
    out.write(str(os.getpid()))
time.sleep(300)
"""


@real_sandbox
@pytest.mark.asyncio
async def test_a_helper_listening_on_every_address_is_reported_and_ended(setup: Setup, capsys: pytest.CaptureFixture) -> None:  # noqa: F811
    lan = lan_address()
    token = f"faden-helper-{uuid.uuid4().hex}"
    manager, deployment_id = setup.manager(sandbox=True, poll_interval=0.5), setup.deployment()
    await setup.run(manager, deployment_id, detached(BINDS.replace("{LAN!r}", repr(lan)), token))
    helper_pid = created = None
    try:
        helper_pid, created = await helper_started(setup, deployment_id)
        binds = (setup.paths.tmp(deployment_id) / "binds.txt").read_text().splitlines()
        with capsys.disabled():
            print("sandbox lets the helper bind:", binds, "(no LAN address on this Mac)" if not lan else "")
        assert binds[:2] == ["0.0.0.0 listening", ":: listening"]
        assert (binds[2:] == [f"{lan} listening"]) if lan else (binds[2:] == [])
        record = manager._record(deployment_id)  # noqa: SLF001
        family = procs.collect(record, manager._leader(record))  # noqa: SLF001
        everything = listeners.outside_families(os.getuid(), {p.pid for p in family}, {record["port"]})
        mine = [o for o in everything if o.pid == helper_pid]
        assert len(mine) == 1 and mine[0].address in ("0.0.0.0", "::", lan) and not mine[0].connection
        await manager._outside_act(mine)  # noqa: SLF001
        await gone(helper_pid)
        record = manager._record(deployment_id)  # noqa: SLF001
        assert record["state"] == "failed" and record["stopped_by"] == "listener" and f"process {helper_pid}" in record["last_error"]
    finally:
        end_helper(helper_pid, created, token)


CONNECTED = """
import os, socket, sys, time
lan = {LAN!r}
server = socket.socket()
server.bind((lan, 0))
server.listen()
with open(os.path.join(sys.argv[2], "port.txt"), "w") as out:
    out.write(str(server.getsockname()[1]))
with open(os.path.join(sys.argv[2], "helper.pid"), "w") as out:
    out.write(str(os.getpid()))
server.settimeout(60)
accepted, _ = server.accept()
server.close()
with open(os.path.join(sys.argv[2], "accepted.txt"), "w") as out:
    out.write("yes")
time.sleep(300)
"""


@real_sandbox
@pytest.mark.asyncio
async def test_a_helper_that_closed_its_listener_and_keeps_a_connection_is_still_reported_and_ended(setup: Setup) -> None:  # noqa: F811
    lan = lan_address()
    if lan is None:
        pytest.skip("no LAN address on this Mac")
    token = f"faden-helper-{uuid.uuid4().hex}"
    manager, deployment_id = setup.manager(sandbox=True, poll_interval=0.5), setup.deployment()
    await setup.run(manager, deployment_id, detached(CONNECTED.replace("{LAN!r}", repr(lan)), token))
    helper_pid = created = None
    client = None
    try:
        helper_pid, created = await helper_started(setup, deployment_id)
        folder = setup.paths.tmp(deployment_id)
        async with asyncio.timeout(10):
            while not (folder / "port.txt").exists() or not (folder / "port.txt").read_text():
                await asyncio.sleep(0.05)
        client = socket.create_connection((lan, int((folder / "port.txt").read_text())), timeout=5, source_address=(lan, 0))
        async with asyncio.timeout(10):
            while not (folder / "accepted.txt").exists():
                await asyncio.sleep(0.05)
        sockets = psutil.Process(helper_pid).net_connections(kind="inet")
        assert [c.status for c in sockets] == [psutil.CONN_ESTABLISHED], sockets  # the listener is closed
        record = manager._record(deployment_id)  # noqa: SLF001
        family = procs.collect(record, manager._leader(record))  # noqa: SLF001
        everything = listeners.outside_families(os.getuid(), {p.pid for p in family}, {record["port"]})
        mine = [o for o in everything if o.pid == helper_pid]
        assert len(mine) == 1 and mine[0].connection and mine[0].address == lan
        assert "had a connection on" in mine[0].describe()
        await manager._outside_act(mine)  # noqa: SLF001
        await gone(helper_pid)
        record = manager._record(deployment_id)  # noqa: SLF001
        assert record["state"] == "failed" and "had a connection on" in record["last_error"]
    finally:
        if client is not None:
            client.close()
        end_helper(helper_pid, created, token)


NETWORK = """
import os, socket, sys, time

def connect(family, host, port):
    with socket.socket(family) as sock:
        sock.settimeout(1.5)
        sock.connect((host, port))
    return "connected"

def attempt(call):
    try:
        return call()
    except OSError as exc:
        return "refused: " + str(exc.strerror)

lines = [
    "peer 127.0.0.1: " + attempt(lambda: connect(socket.AF_INET, "127.0.0.1", {V4})),
    "peer ::1: " + attempt(lambda: connect(socket.AF_INET6, "::1", {V6})),
    "test-net-1: " + attempt(lambda: connect(socket.AF_INET, "192.0.2.1", 80)),
    "name: " + attempt(lambda: socket.getaddrinfo("example.com", 80)[0][4][0]),
]
with open(os.path.join(sys.argv[2], "network.txt"), "w") as out:
    out.write("\\n".join(lines))
with open(os.path.join(sys.argv[2], "helper.pid"), "w") as out:
    out.write(str(os.getpid()))
time.sleep(300)
"""


@real_sandbox
@pytest.mark.asyncio
async def test_a_helper_that_left_the_family_has_the_same_network_rules(setup: Setup, capsys: pytest.CaptureFixture) -> None:  # noqa: F811
    token = f"faden-helper-{uuid.uuid4().hex}"
    manager, deployment_id = setup.manager(sandbox=True, poll_interval=0.5), setup.deployment()
    helper_pid = created = None
    with contextlib.ExitStack() as stack:
        v4 = stack.enter_context(listening_peer(socket.AF_INET, "127.0.0.1"))
        v6 = stack.enter_context(listening_peer(socket.AF_INET6, "::1"))
        code = NETWORK.replace("{V4}", str(v4.getsockname()[1])).replace("{V6}", str(v6.getsockname()[1]))
        await setup.run(manager, deployment_id, detached(code, token))
        try:
            helper_pid, created = await helper_started(setup, deployment_id)
            record = manager._record(deployment_id)  # noqa: SLF001
            assert helper_pid not in {p.pid for p in procs.collect(record, manager._leader(record))}  # noqa: SLF001
            assert not psutil.Process(helper_pid).environ().get(procs.MARKER_ENV)
            lines = (setup.paths.tmp(deployment_id) / "network.txt").read_text().splitlines()
            with capsys.disabled():
                print("helper's network results:", lines)
            assert [line.split(": ")[0] for line in lines] == ["peer 127.0.0.1", "peer ::1", "test-net-1", "name"]
            assert all(": refused: " in line for line in lines), lines
            assert got_no_connection(v4) and got_no_connection(v6)
        finally:
            end_helper(helper_pid, created, token)


# ── no listener outside the engines; a second look before stopping; a look after every stop request ──


def unreadable_entry(pid: int = 5000) -> listeners.Outside:
    return listeners.Outside(pid, 1000.0, "nc", "/usr/bin/nc", unreadable=f"process {pid} did not answer")


async def until_stopped(manager, deployment_id: str) -> dict:
    async with asyncio.timeout(15):
        while (record := manager._record(deployment_id))["stopped_at"] is None:  # noqa: SLF001
            await asyncio.sleep(0.05)
    return record


@pytest.mark.asyncio
async def test_did_not_answer_and_gone_at_the_second_look_stops_nothing(setup: Setup) -> None:  # noqa: F811
    manager, deployment_id = setup.manager(outside_check=True), setup.deployment()
    manager.listener_check_interval_s = INTERVAL
    account = Account(manager)
    await setup.run(manager, deployment_id)
    account.again = lambda entry: []  # gone, or readable with nothing wrong
    account.found = [unreadable_entry()]
    async with asyncio.timeout(15):
        while len(account.again_calls) < 3:
            await asyncio.sleep(0.05)
    status = await manager.native_worker_status({"deployment_id": deployment_id})
    assert status["state"] == "ready" and account.ends == []
    assert manager._record(deployment_id)["stopped_at"] is None  # noqa: SLF001
    assert manager._leftover is None  # noqa: SLF001


@pytest.mark.asyncio
async def test_did_not_answer_and_still_unreadable_at_the_second_look_stops_the_engine_as_before(setup: Setup) -> None:  # noqa: F811
    manager, deployment_id = setup.manager(outside_check=True), setup.deployment()
    manager.listener_check_interval_s = INTERVAL
    account = Account(manager, clears=True)
    await setup.run(manager, deployment_id)
    account.found = [unreadable_entry()]
    record = await until_stopped(manager, deployment_id)
    assert account.again_calls and record["state"] == "failed" and record["stopped_by"] == "listener"
    assert "could not be read" in record["last_error"] and "did not answer" in record["last_error"]


@pytest.mark.asyncio
async def test_did_not_answer_and_a_listener_at_the_second_look_is_what_is_reported(setup: Setup) -> None:  # noqa: F811
    manager, deployment_id = setup.manager(outside_check=True), setup.deployment()
    manager.listener_check_interval_s = INTERVAL
    account = Account(manager, clears=True)
    await setup.run(manager, deployment_id)
    account.again = lambda entry: [listeners.Outside(entry.pid, entry.created, "nc", "/usr/bin/nc", "tcp", "127.0.0.1", 55555)]
    account.found = [unreadable_entry()]
    record = await until_stopped(manager, deployment_id)
    assert "127.0.0.1:55555" in record["last_error"] and account.ends == [5000]


@pytest.mark.asyncio
async def test_the_second_look_is_not_made_when_something_else_is_found_too(setup: Setup) -> None:  # noqa: F811
    manager, deployment_id = setup.manager(outside_check=True), setup.deployment()
    manager.listener_check_interval_s = INTERVAL
    account = Account(manager, clears=True)
    await setup.run(manager, deployment_id)
    account.found = [unreadable_entry(), entry(5001)]
    await until_stopped(manager, deployment_id)
    assert account.again_calls == [] and 5001 in account.ends


def test_the_second_look_at_one_process_says_what_it_is_now() -> None:
    kw = {"own_group": GROUP, "me": 1, "pgid": lambda pid: 77777}
    first = unreadable_entry()

    def again(process, **options):
        def lookup(pid):
            if isinstance(process, Exception):
                raise process
            return process
        return listeners.outside_again(first, ME, set(), (8123,), lookup=lookup, **kw, **options)

    assert again(psutil.NoSuchProcess(5000)) == []  # gone
    assert again(Other(5000, created=2000.0, conns=[conn("tcp", "127.0.0.1", 55555)])) == []  # the pid is another process now
    assert again(Other(5000, conns=[conn("tcp", "127.0.0.1", 55555, psutil.CONN_ESTABLISHED)])) == []  # readable, nothing wrong
    assert [o.unreadable for o in again(Other(5000, error=psutil.AccessDenied(pid=5000)))] != []  # still unreadable
    now = again(Other(5000, conns=[conn("tcp", "127.0.0.1", 55555)]))
    assert [(o.kind, o.address, o.port) for o in now] == [("tcp", "127.0.0.1", 55555)]
    assert again(psutil.AccessDenied(pid=5000)) == [first]  # not known to be gone


@pytest.mark.asyncio
async def test_a_stop_that_finds_no_record_runs_a_look(setup: Setup) -> None:  # noqa: F811
    manager = setup.manager(outside_check=True)
    account = Account(manager)
    result = await manager.stop_native_worker({"deployment_id": "never-started"})
    assert result["stopped"] is False
    assert account.scans >= 1
    await settle(manager)


@pytest.mark.asyncio
async def test_a_stop_that_finds_no_record_ends_a_listener_it_finds(setup: Setup) -> None:  # noqa: F811
    manager = setup.manager(outside_check=True)
    account = Account(manager, [entry()], clears=True)
    assert (await manager.stop_native_worker({"deployment_id": "never-started"}))["stopped"] is False
    await settle(manager)
    assert account.ends == [5000]


@pytest.mark.asyncio
async def test_a_start_without_a_key_that_fails_after_the_process_began_is_rolled_back_with_a_look(setup: Setup) -> None:  # noqa: F811
    manager, deployment_id = setup.manager(outside_check=True), setup.deployment()
    account = Account(manager, [entry()], only_idle=True, clears=True)
    (setup.snapshot / "script.txt").write_text("")

    def broken(*args, **kwargs):
        raise RuntimeError("the start went wrong")

    manager._watch = broken  # noqa: SLF001
    payload = setup.payload(deployment_id)
    assert "watermark_config" not in payload
    account.script = [[]]  # the start's own look finds nothing
    account.only_idle = False
    with pytest.raises(RuntimeError, match="the start went wrong"):
        await manager.start_native_worker(payload)
    await settle(manager)
    assert account.scans == 3 and account.ends == [5000]  # the start's own look, then the pass after the rollback (two looks)
    pid = manager._record(deployment_id)["pid"]  # noqa: SLF001
    assert not psutil.pid_exists(pid) or psutil.Process(pid).status() == psutil.STATUS_ZOMBIE  # the family was ended


# ── real processes outside every family ──


def helper_code(body: str, folder: str) -> str:
    return f"""
import os, socket, sys, time
folder = {folder!r}
def ready():
    with open(os.path.join(folder, "helper.pid"), "w") as out:
        out.write(str(os.getpid()))
{body}
time.sleep(300)
"""


LISTEN_ON = """
sock = socket.socket()
while True:
    try:
        sock.bind(("127.0.0.1", {PORT}))
        break
    except OSError:
        time.sleep(0.02)  # the engine still holds its port
sock.listen()
with open(os.path.join(folder, "port.txt"), "w") as out:
    out.write(str(sock.getsockname()[1]))
ready()
"""

CONNECTED_ON_LOOPBACK = """
server = socket.socket()
server.bind(("127.0.0.1", 0))
server.listen()
client = socket.create_connection(server.getsockname())
accepted, _ = server.accept()
server.close()  # only the two ends of the connection are left
ready()
"""


class Detached:
    """A process of this user in a session of its own (outside every engine's family), and only that one is ever ended."""

    def __init__(self, code: str) -> None:
        self.popen = subprocess.Popen([sys.executable, "-I", "-c", code, f"faden-helper-{uuid.uuid4().hex}"],  # noqa: S603
                                      stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                      start_new_session=True, close_fds=True)

    def end(self) -> None:
        if self.popen.poll() is None:
            self.popen.kill()
        self.popen.wait(timeout=10)


async def wait_for_file(path: Path) -> str:
    async with asyncio.timeout(20):
        while not (path.exists() and path.read_text()):
            await asyncio.sleep(0.05)
    return path.read_text()


@pytest.mark.parametrize(
    "own_port",
    [
        pytest.param(False, id="in the picked range", marks=pytest.mark.skipif(
            sys.platform != "darwin",
            reason="macOS only (a port-0 bind lands in macOS's 49152-65535 range; Linux picks from 32768-60999); runs in the Mac gate",
        )),
        pytest.param(True, id="on the stopped engine's own port"),
    ],
)
@pytest.mark.asyncio
async def test_a_detached_helper_listening_on_loopback_after_its_engine_stopped_is_ended_and_the_next_start_goes_ahead(
    setup: Setup, tmp_path: Path, own_port: bool  # noqa: F811
) -> None:
    manager, deployment_id = setup.manager(outside_check=True, poll_interval=0.5), setup.deployment()
    manager.listener_check_interval_s = 1000.0
    manager._start_idle_look = lambda: None  # noqa: SLF001
    watch = {"pid": None}

    def finder(uid, families, ports):  # the real finder, read-only; only the helper's own pid goes on
        return [o for o in listeners.outside_families(uid, families, ports) if o.pid == watch["pid"]]

    manager._outside_finder = finder  # noqa: SLF001
    port = setup.payload(deployment_id)["port"]
    folder = tmp_path / "helper"
    folder.mkdir()
    helper = Detached(helper_code(LISTEN_ON.replace("{PORT}", str(port if own_port else 0)), str(folder)))
    try:
        await setup.run(manager, deployment_id, port=port)  # the engine serves on `port`
        assert helper.popen.poll() is None
        # While the engine lives, only the engine is looked at (the finder is told about no helper yet).
        assert (await manager.stop_native_worker({"deployment_id": deployment_id, "grace_s": 0.5}))["stopped"] is True
        watch["pid"] = int(await wait_for_file(folder / "helper.pid"))
        helper_port = int((folder / "port.txt").read_text())
        assert (helper_port == port) if own_port else (helper_port >= listeners.FIRST_PICKED_PORT)
        assert psutil.Process(watch["pid"]).net_connections(kind="inet")[0].status == psutil.CONN_LISTEN
        assert [o.pid for o in finder(ME, set(), {port})] == [watch["pid"]], "the helper is found"
        await manager._look_after_stop(deployment_id)  # noqa: SLF001 - what a stop does next
        await gone(watch["pid"])
        record = manager._record(deployment_id)  # noqa: SLF001
        assert record["outside_process"]["pid"] == watch["pid"] and record["outside_process"]["kill"] == "sent"
        assert record["outside_process"]["address"] == f"127.0.0.1:{helper_port}"
        manager._outside_confirm()  # noqa: SLF001
        assert manager._record(deployment_id)["outside_process"]["afterwards"] == "ended"  # noqa: SLF001
        assert manager._leftover is None  # noqa: SLF001
        # The next start is not refused.
        (setup.snapshot / "script.txt").write_text("")
        assert (await manager.start_native_worker(setup.payload(deployment_id, generation=2)))["ok"] is True
    finally:
        helper.end()


@pytest.mark.asyncio
async def test_a_detached_helper_with_only_an_established_loopback_connection_is_not_found(tmp_path: Path) -> None:
    helper = Detached(helper_code(CONNECTED_ON_LOOPBACK, str(tmp_path)))
    try:
        pid = int(await wait_for_file(tmp_path / "helper.pid"))
        sockets = psutil.Process(pid).net_connections(kind="inet")
        assert sockets and {c.status for c in sockets} == {psutil.CONN_ESTABLISHED}, sockets
        assert [o for o in listeners.outside_families(ME, set(), {8123}) if o.pid == pid] == []
    finally:
        helper.end()


# ── the join step's own outside connection is judged like any other ──

STAGED = "/Library/Fadenstack/agent/0.9.0-0123456789ab/faden-agent"


@pytest.mark.asyncio
async def test_a_staged_programs_established_connection_off_loopback_is_reported_ended_and_stops_the_engine(
    setup: Setup, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    # Where an installed-program check exists, make its folder chain pass: root-owned, no link, not writable by others.
    real_program = getattr(listeners, "agent_program", None)
    if real_program is not None:
        chain = ["/", "/Library", "/Library/Fadenstack", "/Library/Fadenstack/agent",
                 "/Library/Fadenstack/agent/0.9.0-0123456789ab", STAGED]

        def lstat(path: str):
            if path not in chain:
                raise FileNotFoundError(path)
            return SimpleNamespace(st_uid=0, st_mode=(stat.S_IFREG if path == STAGED else stat.S_IFDIR) | 0o755)

        monkeypatch.setattr(listeners, "agent_program", lambda: real_program(lstat=lstat, realpath=lambda p: p))
    manager, deployment_id = setup.manager(outside_check=True), setup.deployment()
    manager.listener_check_interval_s = INTERVAL
    account = Account(manager, clears=True)
    join_step = Other(700, name="faden-agent", exe=STAGED, conns=[lan()])
    up = {"engine": False}
    manager._outside_finder = lambda uid, families, ports: (  # noqa: SLF001 - the real rule, over this one fake process
        [] if account.ends or not up["engine"] else listeners.outside_families(
            uid, families, ports, processes=lambda: [join_step], own_group=GROUP, me=1, pgid=lambda pid: 77777))
    await setup.run(manager, deployment_id)
    up["engine"] = True  # the join step starts its connection while the engine runs
    record = await until_stopped(manager, deployment_id)
    assert record["state"] == "failed" and record["stopped_by"] == "listener"
    assert "process 700" in record["last_error"] and f"{LAN}:51000" in record["last_error"]
    assert account.ends == [700]
    assert record["outside_process"]["pid"] == 700 and record["outside_process"]["exe"] == STAGED
