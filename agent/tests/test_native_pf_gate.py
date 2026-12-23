"""The packet-filter gate in the native manager: a start refused, engines stopped at the look.

The manager's check is replaced by one the test sets, so the same tests show what the gate does
(``tests/test_native_packet_filter.py`` covers how the status file is read). Engines are the fake runtime's.
"""

from __future__ import annotations

import asyncio
import hashlib
import sys
import time
from pathlib import Path

import pytest

from faden_agent.native import NativeError, manager as manager_module, packet_filter
from faden_agent.native.packet_filter import Late
from tests.test_native_listeners import Account
from tests.test_native_worker_folders import Setup, setup  # noqa: F401 - the fixture

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX native worker")

SENTENCE = "the packet-filter rule for the service account is not active ({why}); see `faden-agent status`"


class Rule:
    """What the manager's check says; changed by the test."""

    def __init__(self, why: str | None = None) -> None:
        self.why = why

    def __call__(self) -> str | None:
        return self.why


async def until(condition, timeout: float = 20.0) -> bool:  # noqa: ANN001
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() >= deadline:
            return False
        await asyncio.sleep(0.05)
    return True


def service(setup: Setup, rule: Rule, **options):  # noqa: ANN202, F811
    """A manager in service mode (its look at the account's other processes faked clean), with *rule* as the status."""
    manager = setup.manager(outside_check=True, **options)
    Account(manager)
    manager._pf_check = rule  # noqa: SLF001
    return manager


@pytest.mark.asyncio
async def test_a_start_is_refused_with_the_sentence_when_the_rule_is_not_active(setup: Setup) -> None:  # noqa: F811
    rule = Rule("pf is not enabled")
    manager = service(setup, rule)
    with pytest.raises(NativeError) as refused:
        await manager.start_native_worker(setup.payload(setup.deployment()))
    assert str(refused.value) == SENTENCE.format(why="pf is not enabled")
    assert refused.value.error_code == "packet_filter"
    assert manager.capabilities()["native_packet_filter"] == "pf is not enabled"
    assert not list(setup.paths.workers.glob("*.json"))  # nothing was started
    # Once the rule is active the same start goes through, and the capability clears.
    rule.why = None
    deployment_id = setup.deployment()
    await manager.start_native_worker(setup.payload(deployment_id))
    assert manager.capabilities()["native_packet_filter"] is None
    await manager.stop_native_worker({"deployment_id": deployment_id, "grace_s": 0.5})


@pytest.mark.asyncio
async def test_a_check_that_raises_is_not_active(setup: Setup) -> None:  # noqa: F811
    def broken() -> str | None:
        raise OSError("disk")

    manager = service(setup, Rule())
    manager._pf_check = broken  # noqa: SLF001
    with pytest.raises(NativeError, match=r"not active \(the status could not be checked"):
        await manager.start_native_worker(setup.payload(setup.deployment()))


@pytest.mark.asyncio
async def test_an_engine_is_stopped_at_the_look_when_the_rule_stops_being_active(setup: Setup) -> None:  # noqa: F811
    rule = Rule()
    manager, deployment_id = service(setup, rule), setup.deployment()
    manager.listener_check_interval_s = 0.2
    await setup.run(manager, deployment_id)
    assert (await manager.native_worker_status({"deployment_id": deployment_id}))["state"] == "ready"
    rule.why = "pf is not enabled"
    assert await until(lambda: manager._record(deployment_id)["stopped_at"] is not None)  # noqa: SLF001
    record = manager._record(deployment_id)  # noqa: SLF001
    assert record["state"] == "failed" and record["stopped_by"] == "packet_filter"
    assert "packet-filter rule for the service account is not active (pf is not enabled)" in record["last_error"]
    status = await manager.native_worker_status({"deployment_id": deployment_id})
    assert status["state"] == "failed" and status["refused"] == "packet_filter"
    assert manager.capabilities()["native_packet_filter"] == "pf is not enabled"


@pytest.mark.asyncio
async def test_a_late_answer_stops_no_engine_when_the_next_one_comes_in_time(setup: Setup) -> None:  # noqa: F811
    rule = Rule()
    manager, deployment_id = service(setup, rule), setup.deployment()
    manager.listener_check_interval_s = 0.2
    await setup.run(manager, deployment_id)
    for _ in range(2):  # the second time the wait starts from the beginning
        rule.why = Late("the status is 31 s old")
        assert await until(lambda: manager.capabilities()["native_packet_filter"] == "the status is 31 s old")
        await asyncio.sleep(0.6)  # several looks
        assert manager._record(deployment_id)["state"] == "ready"  # noqa: SLF001
        rule.why = None
        assert await until(lambda: manager._pf_late_since is None)  # noqa: SLF001
    await manager.stop_native_worker({"deployment_id": deployment_id, "grace_s": 0.5})


@pytest.mark.asyncio
async def test_an_answer_that_stays_away_stops_the_engine(setup: Setup) -> None:  # noqa: F811
    rule = Rule()
    manager, deployment_id = service(setup, rule), setup.deployment()
    manager.listener_check_interval_s, manager.packet_filter_late_stop_s = 0.2, 1.0
    await setup.run(manager, deployment_id)
    late_from = time.monotonic()
    rule.why = Late("the status is 31 s old")
    assert await until(lambda: manager._record(deployment_id)["stopped_at"] is not None)  # noqa: SLF001
    assert time.monotonic() - late_from >= 1.0
    record = manager._record(deployment_id)  # noqa: SLF001
    assert record["stopped_by"] == "packet_filter" and "the status is 31 s old" in record["last_error"]


@pytest.mark.asyncio
async def test_a_bad_answer_after_a_late_one_stops_the_engine_at_once(setup: Setup) -> None:  # noqa: F811
    rule = Rule()
    manager, deployment_id = service(setup, rule), setup.deployment()
    manager.listener_check_interval_s = 0.2  # and the full wait for a late answer
    await setup.run(manager, deployment_id)
    rule.why = Late("the status is 31 s old")
    assert await until(lambda: manager._pf_late_since is not None)  # noqa: SLF001
    rule.why = "pf is not enabled"
    assert await until(lambda: manager._record(deployment_id)["stopped_at"] is not None)  # noqa: SLF001


def test_the_real_times_with_a_real_status_file(
    setup: Setup, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture  # noqa: F811
) -> None:
    """Late and then fresh, late beyond 90 s, and the filter switched off while the answer is late."""
    folder, rules, clock = tmp_path / "pf-state", tmp_path / "expected.rules", [1_000.0]
    folder.mkdir()
    rules.write_text("pass out quick proto { tcp udp } user 452 keep state\n")

    def job(enabled: int = 1) -> None:
        (folder / "pf.status").write_text(
            f"enabled={enabled}\nrules_match=1\nchecked={int(clock[0])}\n"
            f"anchor_sha={hashlib.sha256(rules.read_bytes()).hexdigest()}\n")

    manager, told = service(setup, Rule()), []
    manager._on_capabilities = lambda c: told.append(c["native_packet_filter"])  # noqa: SLF001
    manager._pf_check = lambda: packet_filter.inactive_reason(  # noqa: SLF001
        folder / "pf.status", rules, now=lambda: clock[0], owner_ok=lambda _st: True)
    monkeypatch.setattr(manager_module.time, "monotonic", lambda: clock[0])

    def look(after: float) -> str | None:
        clock[0] = checked + after
        return manager._packet_filter_stop_reason()  # noqa: SLF001

    with caplog.at_level("WARNING", logger=manager_module.log.name):
        # Late, then fresh.
        checked = clock[0]
        job()
        assert [look(s) for s in (1, 30, 31, 45, 90)] == [None] * 5
        job()
        assert look(91) is None and manager._pf_late_since is None  # noqa: SLF001
        # Late beyond 90 s (30 s, and 60 s from the look that found it late).
        checked = clock[0]
        job()
        assert [look(s) for s in (30, 31, 90)] == [None] * 3
        assert look(91) == "the status is 91 s old"
        # The filter is off while the answer was late: no wait.
        checked = clock[0]
        job()
        assert look(1) is None
        assert look(31) is None and manager._pf_late_since is not None  # noqa: SLF001
        job(enabled=0)
        assert look(32) == "pf is not enabled"
    said = [r.getMessage() for r in caplog.records]
    assert [m.split(". ")[0] for m in said] == [
        "The packet-filter check is late: the status is 31 s old",
        "The packet-filter check answered again after 60 s of waiting: the rule is active.",
        "The packet-filter check is late: the status is 31 s old",
        "The packet-filter check answered again after 61 s of waiting: the rule is active.",
        "The packet-filter check is late: the status is 31 s old",
        "The packet-filter check answered again after 1 s of waiting: pf is not enabled.",
    ]
    assert told == ["the status is 31 s old", None] * 2 + ["the status is 31 s old", "pf is not enabled"]


@pytest.mark.asyncio
async def test_a_start_waits_for_a_late_answer_and_is_refused_when_none_comes(setup: Setup) -> None:  # noqa: F811
    rule = Rule(Late("the status is 3600 s old"))  # a Mac that slept or was restarted
    manager, deployment_id = service(setup, rule), setup.deployment()
    manager.packet_filter_late_start_s = 0.3
    with pytest.raises(NativeError, match=r"not active \(the status is 3600 s old\)") as refused:
        await manager.start_native_worker(setup.payload(deployment_id))
    assert refused.value.error_code == "packet_filter"
    manager.packet_filter_late_start_s = 20.0
    start = asyncio.create_task(manager.start_native_worker(setup.payload(deployment_id)))
    await asyncio.sleep(0.5)
    assert not start.done()
    rule.why = None
    await start
    await manager.stop_native_worker({"deployment_id": deployment_id, "grace_s": 0.5})


@pytest.mark.asyncio
async def test_a_start_that_waits_for_a_late_answer_holds_up_no_stop(
    setup: Setup, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    monkeypatch.setattr(manager_module, "PREVIEW_MAX_ENGINES", 2, raising=False)
    rule = Rule()
    manager, running, next_one = service(setup, rule, max_workers=2), setup.deployment(), setup.deployment()
    manager.listener_check_interval_s = 0.2
    await setup.run(manager, running)
    rule.why = Late("the status is 31 s old")
    start = asyncio.create_task(manager.start_native_worker(setup.payload(next_one)))
    await asyncio.sleep(0.5)
    assert not start.done() and not manager._lock.locked()  # noqa: SLF001
    monkeypatch.setattr(manager, "_listener_violation", lambda *_: "listens on a port of its own")
    asked = time.monotonic()
    assert await until(lambda: manager._record(running)["stopped_at"] is not None)  # noqa: SLF001
    assert time.monotonic() - asked < 10  # the start still waits (up to 30 s)
    assert not start.done()
    rule.why = "pf is not enabled"
    with pytest.raises(NativeError, match=r"not active \(pf is not enabled\)"):
        await start


@pytest.mark.asyncio
async def test_every_engine_is_stopped_by_one_look(setup: Setup, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    monkeypatch.setattr(manager_module, "PREVIEW_MAX_ENGINES", 2, raising=False)
    rule = Rule()
    manager, first, second = service(setup, rule, max_workers=2), setup.deployment(), setup.deployment()
    manager.listener_check_interval_s = 0.2
    await setup.run(manager, first)
    await setup.run(manager, second)
    rule.why = "the loaded rules do not match the installed ones"
    assert await until(lambda: all(manager._record(d)["stopped_at"] for d in (first, second)))  # noqa: SLF001
    assert {manager._record(d)["stopped_by"] for d in (first, second)} == {"packet_filter"}  # noqa: SLF001


@pytest.mark.asyncio
async def test_the_gate_is_off_in_a_developer_build_outside_the_service(
    setup: Setup, caplog: pytest.LogCaptureFixture  # noqa: F811
) -> None:
    manager = setup.manager()  # not service mode, and sys.frozen is not set under pytest
    manager._pf_check = Rule("pf is not enabled")  # noqa: SLF001
    with caplog.at_level("INFO", logger=manager_module.log.name):
        for _ in range(2):
            deployment_id = setup.deployment()
            await manager.start_native_worker(setup.payload(deployment_id))
            await manager.stop_native_worker({"deployment_id": deployment_id, "grace_s": 0.5})
    assert manager.capabilities()["native_packet_filter"] is None
    said = [r for r in caplog.records if "packet-filter rule is not checked" in r.getMessage()]
    assert len(said) == 1  # the start log says so once


@pytest.mark.asyncio
async def test_a_packaged_build_outside_the_service_starts_no_engine(
    setup: Setup, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    manager = setup.manager()
    manager._pf_check = Rule()  # noqa: SLF001 - even a rule that is fine does not help
    with pytest.raises(NativeError, match="this build runs engines only as the Fadenstack service") as refused:
        await manager.start_native_worker(setup.payload(setup.deployment()))
    assert refused.value.error_code == "not_service"
    assert not list(setup.paths.workers.glob("*.json"))


@pytest.mark.asyncio
async def test_the_frozen_check_can_be_set_by_the_caller(setup: Setup) -> None:  # noqa: F811
    manager = setup.manager(frozen=True)
    with pytest.raises(NativeError, match="only as the Fadenstack service"):
        await manager.start_native_worker(setup.payload(setup.deployment()))


@pytest.mark.asyncio
async def test_a_packaged_build_in_the_service_always_checks(
    setup: Setup, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    rule = Rule("no status from the packet-filter job")
    manager = service(setup, rule)
    with pytest.raises(NativeError, match="not active \\(no status from the packet-filter job\\)"):
        await manager.start_native_worker(setup.payload(setup.deployment()))
    rule.why = None
    deployment_id = setup.deployment()
    await manager.start_native_worker(setup.payload(deployment_id))
    await manager.stop_native_worker({"deployment_id": deployment_id, "grace_s": 0.5})


@pytest.mark.asyncio
async def test_the_real_check_refuses_when_there_is_no_status_file(setup: Setup, tmp_path: Path) -> None:  # noqa: F811
    manager = service(setup, Rule())
    manager._pf_check = lambda: packet_filter.inactive_reason(tmp_path / "pf.status", tmp_path / "expected.rules")  # noqa: SLF001
    with pytest.raises(NativeError, match=r"not active \(no status from the packet-filter job\)"):
        await manager.start_native_worker(setup.payload(setup.deployment()))


