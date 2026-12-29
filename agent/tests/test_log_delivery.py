"""No log line Loki still takes is dropped on its way there: the log on disk is the queue.

Each shipper moved its cursor as soon as it had read, whether Loki took the
lines or not, so every failed push -- every restart of the server -- lost
them. The journal reader also asked for the *last* N entries after its
cursor, skipping the middle of anything longer than one batch.

Loki takes nothing older than a week, and refused the whole push for one such
line; a cursor waiting for that push never moved. Those lines are left out.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

from faden_agent import log_collector
from faden_agent.container_log_forwarder import ContainerLogForwarder
from faden_agent.log_collector import LogCollector, LogEntry
from faden_agent.log_cursors import LogCursors
from faden_agent.loki_client import LokiClient

pytestmark = pytest.mark.anyio()


# ── the journal ──────────────────────────────────────────────────────────


class _Journalctl:
    """Stands in for ``journalctl --output=json``: the entries after a cursor, oldest first."""

    calls: list[list[str]] = []

    def __init__(self, cmd: list[str], **_: Any) -> None:
        type(self).calls.append(cmd)
        after = cmd[cmd.index("--after-cursor") + 1] if "--after-cursor" in cmd else None
        start = int(after.removeprefix("c")) + 1 if after else 0
        self.stdout = iter(
            json.dumps({"__CURSOR": f"c{i}", "__REALTIME_TIMESTAMP": str(1_790_000_000_000_000 + i),
                        "MESSAGE": f"entry {i}", "PRIORITY": "6", "SYSLOG_IDENTIFIER": "faden-agent",
                        "_PID": "42", "_HOSTNAME": "gpu-01"}) + "\n"
            for i in range(start, 25)
        )

    def poll(self) -> None:
        return None

    def kill(self) -> None:
        pass

    def wait(self) -> int:
        return 0


def test_the_journal_is_read_forward_from_the_cursor_one_batch_at_a_time(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(log_collector.sys, "platform", "linux")
    monkeypatch.setattr("subprocess.Popen", _Journalctl)
    _Journalctl.calls = []
    collector = LogCollector(max_lines=10)

    seen: list[str] = []
    position = "c-1"  # a cursor before the first entry
    for _ in range(4):
        entries, position = collector._collect_sync(position)
        seen += [entry.line.split(": ", 1)[1] for entry in entries]

    assert seen == [f"entry {i}" for i in range(25)], "nothing skipped, nothing twice"
    assert all("--lines=10" not in call for call in _Journalctl.calls)


def test_a_journal_entry_keeps_its_time_its_source_and_its_severity() -> None:
    entry = LogCollector._journal_entry({
        "__REALTIME_TIMESTAMP": "1790749780000000", "MESSAGE": list(b"bytes \xff message"),
        "PRIORITY": "3", "SYSLOG_IDENTIFIER": "faden-agent", "_PID": "7", "_HOSTNAME": "gpu-02",
    })
    assert entry.timestamp_ns == 1_790_749_780_000_000_000
    assert entry.level == "error"
    assert entry.line.endswith("gpu-02 faden-agent[7]: bytes � message")


# ── container logs ───────────────────────────────────────────────────────


class _Runtime:
    def __init__(self, lines: list[str]) -> None:
        self.lines = lines
        self.since: list[str | None] = []

    async def logs(self, name: str, *, tail: str | None, since: str | None, timestamps: bool) -> tuple[int, str]:
        self.since.append(since)
        kept = [line for line in self.lines if since is None or line.split(" ", 1)[0] >= since]
        return 0, "\n".join(kept)


class _Loki:
    def __init__(self) -> None:
        self.down = False
        self.sent: list[str] = []

    async def push_streams(self, *, labels: dict[str, str], entries: list) -> bool:
        if self.down:
            return False
        self.sent += [text for _, text in entries]
        return True


class _State:
    class state:  # noqa: N801 - mirrors StateStore.state
        workloads = {"rt-1": {"container_name": "faden-rt-1"}}


def _line(i: int) -> str:
    return f"2026-09-30T06:{i // 60:02d}:{i % 60:02d}.000000000Z line {i}"


async def test_container_lines_loki_refused_are_sent_again(tmp_path: Path) -> None:
    runtime, loki = _Runtime([_line(0), _line(1)]), _Loki()
    cursors = LogCursors(tmp_path / "log-cursors.json")
    forwarder = ContainerLogForwarder(runtime=runtime, state_store=_State(), loki=loki, host="h", cursors=cursors)

    loki.down = True
    await forwarder._collect_all()
    assert forwarder._cursors == {}

    loki.down = False
    await forwarder._collect_all()
    assert loki.sent == ["line 0", "line 1"]
    # Kept for the next agent: a restart resumes here.
    assert LogCursors(tmp_path / "log-cursors.json").get("container:rt-1") == _line(1).split(" ")[0]


async def test_a_container_backlog_drains_over_passes(monkeypatch: pytest.MonkeyPatch) -> None:
    from faden_agent import container_log_forwarder

    monkeypatch.setattr(container_log_forwarder, "_MAX_LINES_PER_PASS", 4)
    runtime, loki = _Runtime([_line(i) for i in range(10)]), _Loki()
    forwarder = ContainerLogForwarder(runtime=runtime, state_store=_State(), loki=loki, host="h")
    for _ in range(4):
        await forwarder._collect_all()
    # ``--since`` includes the line it names, which Loki takes as the same entry again.
    assert sorted(set(loki.sent), key=lambda t: int(t.split()[1])) == [f"line {i}" for i in range(10)]


# ── lines older than Loki takes ──────────────────────────────────────────

_DAY_NS = 24 * 3600 * 1_000_000_000


def _loki_client(posted: list[dict[str, Any]], status: int = 204) -> LokiClient:
    def handler(request: httpx.Request) -> httpx.Response:
        posted.append(json.loads(request.content))
        return httpx.Response(status)

    return LokiClient(loki_url="http://loki", labels={"job": "node-agent"},
                      http=httpx.AsyncClient(transport=httpx.MockTransport(handler)))


def _sent(posted: list[dict[str, Any]]) -> list[str]:
    return [value[1] for push in posted for stream in push["streams"] for value in stream["values"]]


async def test_lines_older_than_a_week_are_left_out_and_the_rest_sent() -> None:
    posted: list[dict[str, Any]] = []
    now = time.time_ns()
    lines = [LogEntry(now - 42 * _DAY_NS, "from an earlier install"), LogEntry(now - 6 * _DAY_NS, "six days old"),
             LogEntry(now, "today")]
    assert await _loki_client(posted).push(lines)
    assert _sent(posted) == ["six days old", "today"]


async def test_a_push_of_only_too_old_lines_sends_nothing_and_counts_as_taken() -> None:
    # Loki answers such a push with 400; the journal position waited for it and never moved
    # (seen with a position left from an earlier install, 42 days back).
    posted: list[dict[str, Any]] = []
    client = _loki_client(posted, status=400)
    too_old = time.time_ns() - LokiClient.MAX_AGE_SEC * 1_000_000_000 - 1
    assert await client.push([LogEntry(too_old, "old")])
    assert await client.push_streams(labels={"container": "faden-rt-1"}, entries=[(too_old, "old")])
    assert posted == []


async def test_container_lines_older_than_a_week_are_left_out_with_a_warning(caplog: pytest.LogCaptureFixture) -> None:
    posted: list[dict[str, Any]] = []
    now = time.time_ns()
    with caplog.at_level("WARNING", logger="faden_agent.loki_client"):
        assert await _loki_client(posted).push_streams(
            labels={"container": "faden-rt-1"}, entries=[(now - 8 * _DAY_NS, "old"), (now, "new")])
    assert _sent(posted) == ["new"]
    # The gap in the central log is named: which stream, and from when to when.
    assert "Left out 1 log lines of faden-rt-1 from " in caplog.text


async def test_a_refused_push_of_recent_lines_still_counts_as_refused() -> None:
    posted: list[dict[str, Any]] = []
    assert not await _loki_client(posted, status=400).push([LogEntry(time.time_ns(), "today")])
    assert _sent(posted) == ["today"]
