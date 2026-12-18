"""An engine that listens off loopback, or on a port it may not use, is stopped by the agent."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import socket
import sys
import time
import uuid
from types import SimpleNamespace

import psutil
import pytest

from faden_agent.native import NativeError, listeners, manager as manager_module, proc as procs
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


def test_a_listener_on_loopback_in_the_allowed_ports_causes_nothing_and_another_live_engines_port_is_allowed() -> None:
    assert find([Other(5000, conns=[conn("tcp", "127.0.0.1", 55555), conn("tcp", "::1", 61000)])]) == []
    assert find([Other(5000, conns=[conn("tcp", "127.0.0.1", 8222)])], ports=(8123, 8222)) == []
    assert len(find([Other(5000, conns=[conn("tcp", "127.0.0.1", 8222)])], ports=(8123,))) == 1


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
    """What the manager asks of the account's other processes, with fakes in place of the real ones."""

    def __init__(self, manager, found: list[listeners.Outside] | None = None, gone: bool = True) -> None:
        self.found, self.gone, self.scans, self.ends = list(found or []), gone, 0, []
        manager._outside_finder = self.finder
        manager._outside_end = self.end
        manager._outside_still = lambda e: not self.gone

    def finder(self, uid, families, ports):
        assert uid == ME
        self.scans += 1
        return list(self.found)

    def end(self, found, uid):
        self.ends.append(found.pid)
        return "sent"


@pytest.mark.asyncio
async def test_the_engines_are_stopped_with_the_process_named_and_it_is_ended(
    setup: Setup, caplog: pytest.LogCaptureFixture  # noqa: F811
) -> None:
    manager, deployment_id = setup.manager(outside_check=True), setup.deployment()
    account = Account(manager)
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
    assert record["outside_process"]["kill"] == "sent" and record["outside_process"]["exe"] == "/usr/bin/nc"
    assert any("Outside process 5000 (nc, /usr/bin/nc)" in r.getMessage() and "kill sent" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
@pytest.mark.parametrize(("gone", "said"), [(True, "ended"), (False, "still running")])
async def test_the_next_pass_records_whether_the_ended_process_is_gone(setup: Setup, gone: bool, said: str) -> None:  # noqa: F811
    manager, deployment_id = setup.manager(outside_check=True), setup.deployment()
    account = Account(manager, gone=gone)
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
