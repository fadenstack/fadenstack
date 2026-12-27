"""Shipping Ray Serve replica logs to Loki.

The runtime container idles on ``sleep infinity`` and every replica writes to
its own file inside it, so the container's console is permanently empty. The
deployment log panel showed nothing at all for a deployment that was serving,
and reading the files on demand costs a node round trip per page and cannot
stream.

The mechanism is a tail, and tails go wrong in specific ways. What is pinned
here is the handling of those, because each one loses or duplicates log lines
silently:

  * a file rotated under us, where the path is reused by a new inode;
  * a read landing mid-line;
  * a file truncated in place;
  * a first sighting, where shipping the whole history would flood Loki with
    stale lines stamped with today's time.
"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from pathlib import Path

import pytest

from faden_agent import ray_log_forwarder
from faden_agent.log_cursors import LogCursors
from faden_agent.ray_log_forwarder import RayServeLogForwarder

pytestmark = pytest.mark.anyio()

APP = "faden-b64e389b-58ae-4b1d-a754-1f9f48e22220"
REPLICA_FILE = f"replica_{APP}_LLMServer_Qwen2_5-0_5B-Instruct_wib8cvxx.log"


class _Loki:
    """Records pushes instead of sending them."""

    def __init__(self) -> None:
        self.pushes: list[tuple[dict[str, str], list[tuple[int, str]]]] = []
        #: While True, every push is refused (Loki or the backend unreachable).
        self.down = False

    async def push_streams(self, *, labels: dict[str, str], entries: list) -> bool:
        if self.down:
            return False
        self.pushes.append((dict(labels), list(entries)))
        return True

    @property
    def lines(self) -> list[str]:
        return [text for _, entries in self.pushes for _, text in entries]


@pytest.fixture()
def serve_dir(tmp_path: Path) -> Path:
    """``session_latest/logs/serve``, as Ray lays it out."""
    path = tmp_path / "session_latest" / "logs" / "serve"
    path.mkdir(parents=True)
    return path


def _forwarder(tmp_path: Path, loki: _Loki) -> RayServeLogForwarder:
    return RayServeLogForwarder(loki=loki, host="192.0.2.71", session_dir=str(tmp_path))


def _entry(message: str, level: str = "INFO") -> str:
    return json.dumps(
        {
            "asctime": "2026-09-22T09:00:00Z",
            "levelname": level,
            "message": message,
            "deployment": "LLMServer",
        }
    )


# ── the ordinary path ────────────────────────────────────────────────────


async def test_new_lines_are_shipped(serve_dir: Path, tmp_path: Path) -> None:
    loki = _Loki()
    forwarder = _forwarder(tmp_path, loki)
    log_file = serve_dir / REPLICA_FILE
    log_file.write_text(_entry("first") + "\n", encoding="utf-8")

    # First pass establishes the cursor at the end.
    await forwarder._collect_all()
    assert loki.lines == []

    log_file.write_text(
        _entry("first") + "\n" + _entry("second") + "\n", encoding="utf-8"
    )
    await forwarder._collect_all()

    assert any("second" in line for line in loki.lines)


async def test_a_first_sighting_does_not_ship_the_whole_history(
    serve_dir: Path, tmp_path: Path
) -> None:
    """A cluster up for days would otherwise flood Loki on every agent restart.

    Worse than the volume: those lines would arrive stamped with the moment
    the agent came back, so a week of history would land as a spike of
    "now".
    """
    loki = _Loki()
    log_file = serve_dir / REPLICA_FILE
    log_file.write_text("".join(_entry(f"old {i}") + "\n" for i in range(500)), encoding="utf-8")

    await _forwarder(tmp_path, loki)._collect_all()

    assert loki.pushes == []


async def test_lines_are_not_shipped_twice(serve_dir: Path, tmp_path: Path) -> None:
    loki = _Loki()
    forwarder = _forwarder(tmp_path, loki)
    log_file = serve_dir / REPLICA_FILE
    log_file.write_text(_entry("a") + "\n", encoding="utf-8")
    await forwarder._collect_all()

    with log_file.open("a", encoding="utf-8") as handle:
        handle.write(_entry("b") + "\n")
    await forwarder._collect_all()
    await forwarder._collect_all()

    assert sum("\"b\"" in line or "b" == json.loads(line)["message"] for line in loki.lines) == 1


# ── the ways a tail goes wrong ───────────────────────────────────────────


async def test_a_read_landing_mid_line_waits_for_the_rest(
    serve_dir: Path, tmp_path: Path
) -> None:
    """Shipping a fragment splits one entry across two, and breaks its JSON.

    The cursor must stay before the partial line so the next pass picks it up
    whole.
    """
    loki = _Loki()
    forwarder = _forwarder(tmp_path, loki)
    log_file = serve_dir / REPLICA_FILE
    log_file.write_text(_entry("complete") + "\n", encoding="utf-8")
    await forwarder._collect_all()

    # A line still being written: no trailing newline yet.
    with log_file.open("a", encoding="utf-8") as handle:
        handle.write('{"message": "half')
    await forwarder._collect_all()
    assert loki.lines == [], "a partial line was shipped"

    with log_file.open("a", encoding="utf-8") as handle:
        handle.write(' written"}\n')
    await forwarder._collect_all()

    assert len(loki.lines) == 1
    assert json.loads(loki.lines[0])["message"] == "half written"


async def test_a_rotated_file_is_read_from_the_start(
    serve_dir: Path, tmp_path: Path
) -> None:
    """Ray reuses the path with a new inode.

    A cursor keyed on the path would resume at the old offset into a new
    file, skipping its beginning or reading past its end -- and would do so
    silently.
    """
    loki = _Loki()
    forwarder = _forwarder(tmp_path, loki)
    log_file = serve_dir / REPLICA_FILE
    log_file.write_text("".join(_entry(f"old {i}") + "\n" for i in range(50)), encoding="utf-8")
    await forwarder._collect_all()

    # Rotate: the old file moves aside and a fresh, much smaller one appears.
    log_file.rename(serve_dir / (REPLICA_FILE + ".1"))
    log_file.write_text(_entry("after rotation") + "\n", encoding="utf-8")

    await forwarder._collect_all()

    assert any("after rotation" in line for line in loki.lines)


async def test_a_file_truncated_in_place_is_re_read(
    serve_dir: Path, tmp_path: Path
) -> None:
    """``> file`` keeps the inode and resets the size.

    Resuming at the old offset would read nothing, forever.
    """
    loki = _Loki()
    forwarder = _forwarder(tmp_path, loki)
    log_file = serve_dir / REPLICA_FILE
    log_file.write_text("".join(_entry(f"x {i}") + "\n" for i in range(50)), encoding="utf-8")
    await forwarder._collect_all()

    log_file.write_text(_entry("after truncation") + "\n", encoding="utf-8")
    await forwarder._collect_all()

    assert any("after truncation" in line for line in loki.lines)


async def test_a_replica_that_goes_away_does_not_leak_a_cursor(
    serve_dir: Path, tmp_path: Path
) -> None:
    """A long-lived agent would otherwise hold one entry per replica ever seen."""
    loki = _Loki()
    forwarder = _forwarder(tmp_path, loki)
    log_file = serve_dir / REPLICA_FILE
    log_file.write_text(_entry("hello") + "\n", encoding="utf-8")
    await forwarder._collect_all()
    assert len(forwarder._cursors) == 1

    log_file.unlink()
    await forwarder._collect_all()

    assert forwarder._cursors == {}


# ── labels ───────────────────────────────────────────────────────────────


async def test_the_stream_is_labelled_for_the_deployment_panel(
    serve_dir: Path, tmp_path: Path
) -> None:
    loki = _Loki()
    forwarder = _forwarder(tmp_path, loki)
    log_file = serve_dir / REPLICA_FILE
    log_file.write_text(_entry("a") + "\n", encoding="utf-8")
    await forwarder._collect_all()
    with log_file.open("a", encoding="utf-8") as handle:
        handle.write(_entry("b") + "\n")
    await forwarder._collect_all()

    labels, _ = loki.pushes[0]
    # Its own job: an operator reading a workload's logs should not have to
    # filter the agent's out.
    assert labels["job"] == "ray-serve"
    assert labels["host"] == "192.0.2.71"
    assert labels["app"] == APP
    assert labels["deployment"] == "LLMServer_Qwen2_5-0_5B-Instruct"
    assert labels["replica"] == "wib8cvxx"


async def test_a_batch_of_mixed_levels_does_not_mislabel_any_of_them(
    serve_dir: Path, tmp_path: Path
) -> None:
    """A Loki label belongs to a stream, not to a line.

    One push carrying both an INFO and an ERROR would have to pick one
    ``level`` for both, and whichever it picked would be wrong about the
    other -- so an error would be invisible to ``{level="error"}``.
    """
    loki = _Loki()
    forwarder = _forwarder(tmp_path, loki)
    log_file = serve_dir / REPLICA_FILE
    log_file.write_text(_entry("a") + "\n", encoding="utf-8")
    await forwarder._collect_all()

    with log_file.open("a", encoding="utf-8") as handle:
        handle.write(_entry("fine", "INFO") + "\n")
        handle.write(_entry("broken", "ERROR") + "\n")
    await forwarder._collect_all()

    by_level = {labels["level"]: entries for labels, entries in loki.pushes}
    assert set(by_level) == {"info", "error"}
    assert "broken" in by_level["error"][0][1]


async def test_a_plain_text_line_still_ships(serve_dir: Path, tmp_path: Path) -> None:
    """Logs from before JSON encoding took effect, or from another component.

    Dropping them would mean the panel silently omits exactly the lines
    written while something was going wrong with the configuration.
    """
    loki = _Loki()
    forwarder = _forwarder(tmp_path, loki)
    log_file = serve_dir / REPLICA_FILE
    log_file.write_text(_entry("a") + "\n", encoding="utf-8")
    await forwarder._collect_all()

    with log_file.open("a", encoding="utf-8") as handle:
        handle.write("INFO 2026-09-22 plain old line\n")
    await forwarder._collect_all()

    assert any("plain old line" in line for line in loki.lines)
    labels, _ = loki.pushes[0]
    assert labels["level"] == "unknown"


async def test_the_json_timestamp_is_used_not_the_arrival_time(
    serve_dir: Path, tmp_path: Path
) -> None:
    """Otherwise a burst of lines all land at the moment they were read."""
    loki = _Loki()
    forwarder = _forwarder(tmp_path, loki)
    log_file = serve_dir / REPLICA_FILE
    log_file.write_text(_entry("a") + "\n", encoding="utf-8")
    await forwarder._collect_all()

    with log_file.open("a", encoding="utf-8") as handle:
        handle.write(_entry("b") + "\n")
    await forwarder._collect_all()

    (_, entries), = [(l, e) for l, e in loki.pushes if e]
    ts_ns, _ = entries[0]
    expected = datetime(2026, 9, 22, 9, 0, tzinfo=UTC)
    assert ts_ns == int(expected.timestamp() * 1_000_000_000)


# ── nothing to do ────────────────────────────────────────────────────────


async def test_a_node_not_running_ray_is_not_an_error(tmp_path: Path) -> None:
    loki = _Loki()
    await _forwarder(tmp_path, loki)._collect_all()
    assert loki.pushes == []


async def test_files_that_are_not_replica_logs_are_ignored(
    serve_dir: Path, tmp_path: Path
) -> None:
    """The proxy's log lives in the same directory and is a different stream."""
    loki = _Loki()
    forwarder = _forwarder(tmp_path, loki)
    (serve_dir / "proxy_10.100.0.1.log").write_text("proxy line\n", encoding="utf-8")
    await forwarder._collect_all()
    assert forwarder._cursors == {}


# ── finding the session at all ───────────────────────────────────────────


async def test_the_session_is_found_without_the_symlink(tmp_path: Path) -> None:
    """``session_latest`` cannot be followed from the host side of the mount.

    Ray writes that link with an absolute path, and the path it records is
    the one inside the container (``/tmp/ray/session_...``). Read through the
    host's side of the bind mount it points at a directory that does not
    exist, so the link resolves to nothing. Found on hardware: the mount was
    correct, the files were there, and the forwarder shipped nothing.
    """
    session = tmp_path / "session_2026-09-22_09-36-02_847722_88"
    serve = session / "logs" / "serve"
    serve.mkdir(parents=True)
    (serve / REPLICA_FILE).write_text(_entry("a") + "\n", encoding="utf-8")

    loki = _Loki()
    forwarder = _forwarder(tmp_path, loki)
    assert forwarder._serve_log_dir() == serve


async def test_a_dangling_session_latest_does_not_hide_the_real_one(
    tmp_path: Path,
) -> None:
    """Exactly the hardware case: a broken link beside a real directory."""
    session = tmp_path / "session_2026-09-22_09-36-02_847722_88"
    serve = session / "logs" / "serve"
    serve.mkdir(parents=True)
    link = tmp_path / "session_latest"
    try:
        link.symlink_to("/tmp/ray/session_that_does_not_exist", target_is_directory=True)
    except (OSError, NotImplementedError):  # pragma: no cover - needs privilege
        pytest.skip("this platform will not create the symlink")

    forwarder = _forwarder(tmp_path, _Loki())
    assert forwarder._serve_log_dir() == serve


async def test_the_newest_session_wins(tmp_path: Path) -> None:
    """A node that has hosted several clusters keeps the old directories."""
    import os
    import time

    older = tmp_path / "session_2026-09-01_00-00-00_1_1" / "logs" / "serve"
    newer = tmp_path / "session_2026-09-22_09-36-02_2_2" / "logs" / "serve"
    older.mkdir(parents=True)
    newer.mkdir(parents=True)
    past = time.time() - 86_400
    os.utime(older.parent.parent, (past, past))

    forwarder = _forwarder(tmp_path, _Loki())
    assert forwarder._serve_log_dir() == newer


async def test_rays_own_timestamp_format_is_understood(
    serve_dir: Path, tmp_path: Path
) -> None:
    """Ray writes logging's default ``asctime``: a space and a comma.

    ``2026-09-22 09:48:00,673``. ``fromisoformat`` rejects the comma, so every
    line fell back to its arrival time -- close enough to look right on a
    quiet cluster, and wrong enough to reorder a burst.
    """
    loki = _Loki()
    forwarder = _forwarder(tmp_path, loki)
    log_file = serve_dir / REPLICA_FILE
    log_file.write_text("{}\n", encoding="utf-8")
    await forwarder._collect_all()

    with log_file.open("a", encoding="utf-8") as handle:
        handle.write(
            json.dumps(
                {
                    "asctime": "2026-09-22 09:48:00,673",
                    "levelname": "INFO",
                    "message": "Finished initializing replica.",
                }
            )
            + "\n"
        )
    await forwarder._collect_all()

    (_, entries), = [(l, e) for l, e in loki.pushes if e]
    ts_ns, _ = entries[0]
    expected = datetime(2026, 9, 22, 9, 48, 0, 673_000, tzinfo=UTC)
    assert ts_ns == int(expected.timestamp() * 1_000_000_000)


# ── nothing is dropped: the file is the queue ─────────────────────────────


async def test_lines_loki_did_not_take_are_sent_on_the_next_pass(serve_dir: Path, tmp_path: Path) -> None:
    """A push that fails used to advance the cursor anyway: every server restart lost lines."""
    loki = _Loki()
    forwarder = _forwarder(tmp_path, loki)
    log_file = serve_dir / REPLICA_FILE
    log_file.write_text(_entry("a") + "\n", encoding="utf-8")
    await forwarder._collect_all()

    with log_file.open("a", encoding="utf-8") as handle:
        handle.write(_entry("during the outage") + "\n")
    loki.down = True
    await forwarder._collect_all()
    loki.down = False
    await forwarder._collect_all()

    assert [json.loads(line)["message"] for line in loki.lines] == ["during the outage"]


async def test_a_burst_drains_over_passes_rather_than_being_dropped(
    serve_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ray_log_forwarder, "_MAX_READ_BYTES", 400)
    loki = _Loki()
    forwarder = _forwarder(tmp_path, loki)
    log_file = serve_dir / REPLICA_FILE
    log_file.write_text("", encoding="utf-8")
    await forwarder._collect_all()

    with log_file.open("a", encoding="utf-8") as handle:
        handle.write("".join(_entry(f"line {i}") + "\n" for i in range(40)))
    for _ in range(40):
        await forwarder._collect_all()

    assert [json.loads(line)["message"] for line in loki.lines] == [f"line {i}" for i in range(40)]


async def test_a_restarted_agent_resumes_where_it_stopped(serve_dir: Path, tmp_path: Path) -> None:
    """Lines written while the agent was down are sent when it is back, not skipped."""
    cursors = tmp_path / "log-cursors.json"
    log_file = serve_dir / REPLICA_FILE
    log_file.write_text(_entry("before") + "\n", encoding="utf-8")
    first = RayServeLogForwarder(loki=_Loki(), host="h", session_dir=str(tmp_path), cursors=LogCursors(cursors))
    await first._collect_all()

    with log_file.open("a", encoding="utf-8") as handle:
        handle.write(_entry("while it was down") + "\n")
    loki = _Loki()
    again = RayServeLogForwarder(loki=loki, host="h", session_dir=str(tmp_path), cursors=LogCursors(cursors))
    await again._collect_all()

    assert [json.loads(line)["message"] for line in loki.lines] == ["while it was down"]


async def test_a_rotated_file_is_finished_before_the_new_one(serve_dir: Path, tmp_path: Path) -> None:
    loki = _Loki()
    forwarder = _forwarder(tmp_path, loki)
    log_file = serve_dir / REPLICA_FILE
    log_file.write_text(_entry("old") + "\n", encoding="utf-8")
    await forwarder._collect_all()

    with log_file.open("a", encoding="utf-8") as handle:
        handle.write(_entry("last before rotation") + "\n")
    log_file.rename(serve_dir / (REPLICA_FILE + ".1"))
    log_file.write_text(_entry("first after rotation") + "\n", encoding="utf-8")
    await forwarder._collect_all()

    assert {json.loads(line)["message"] for line in loki.lines} == {"last before rotation", "first after rotation"}


async def test_lines_rotated_away_before_they_were_sent_are_reported(serve_dir: Path, tmp_path: Path) -> None:
    loki = _Loki()
    forwarder = _forwarder(tmp_path, loki)
    log_file = serve_dir / REPLICA_FILE
    log_file.write_text(_entry("a") + "\n", encoding="utf-8")
    await forwarder._collect_all()
    with log_file.open("a", encoding="utf-8") as handle:
        handle.write(_entry("never sent") + "\n")
    loki.down = True
    await forwarder._collect_all()

    log_file.unlink()  # Ray deleted it before Loki was back
    loki.down = False
    await forwarder._collect_all()

    assert any("rotated away before they could be sent" in line for line in loki.lines)


# ── the engine behind a replica ───────────────────────────────────────────

WORKER_ID = "2335e3e9602c6f404fe66daba2681511b773f828def4d25fefba02f5"


async def test_the_engine_output_of_a_replica_is_shipped_as_its_own_stream(
    serve_dir: Path, tmp_path: Path
) -> None:
    """The root cause of a failed start is only in the replica process's console."""
    loki = _Loki()
    forwarder = _forwarder(tmp_path, loki)
    (serve_dir / REPLICA_FILE).write_text(
        json.dumps({"levelname": "INFO", "message": "Started initializing replica.", "worker_id": WORKER_ID}) + "\n",
        encoding="utf-8",
    )
    engine = serve_dir.parent / f"worker-{WORKER_ID}-04000000-12809.err"
    engine.write_text("", encoding="utf-8")
    (serve_dir.parent / "worker-ffffffffffffffffffffffffffffffff-01-1.err").write_text("someone else\n", encoding="utf-8")
    await forwarder._collect_all()

    with engine.open("a", encoding="utf-8") as handle:
        handle.write("\x1b[36m(EngineCore pid=13728)\x1b[0m ERROR 09-30 06:44:12 [core.py:1349] EngineCore failed to start.\n")
        handle.write("(EngineCore pid=13728) ValueError: There is no module or parameter named 'ngram_embedding.weight_scale'\n")
    await forwarder._collect_all()

    engine_pushes = [(labels, entries) for labels, entries in loki.pushes if labels["source"] == "engine"]
    assert engine_pushes and all(labels["app"] == APP for labels, _ in engine_pushes)
    assert {labels["level"] for labels, _ in engine_pushes} == {"error"}
    texts = [text for _, entries in engine_pushes for _, text in entries]
    assert texts[0] == "(EngineCore pid=13728) ERROR 09-30 06:44:12 [core.py:1349] EngineCore failed to start."
    assert "weight_scale" in texts[1]
    assert not any("someone else" in line for line in loki.lines)


async def test_two_tracebacks_in_one_second_come_back_in_the_order_they_were_written(
    serve_dir: Path, tmp_path: Path
) -> None:
    """vLLM stamps to the second; a traceback's own lines carry no time.

    Each traceback took its ERROR line's second plus a nanosecond per line, so
    two requests failing in the same second (a replica shutting down under
    load) had the same times line for line. Loki sorts by time: the page read
    six "Traceback" lines, then six first frames. Every line of a file now
    goes strictly after the one before it -- across passes too.
    """
    loki = _Loki()
    forwarder = _forwarder(tmp_path, loki)
    (serve_dir / REPLICA_FILE).write_text(
        json.dumps({"levelname": "INFO", "message": "Started initializing replica.", "worker_id": WORKER_ID}) + "\n",
        encoding="utf-8",
    )
    engine = serve_dir.parent / f"worker-{WORKER_ID}-04000000-12809.err"
    engine.write_text("", encoding="utf-8")
    await forwarder._collect_all()

    one = [
        "ERROR 10-03 23:24:34 [server.py:1] Exception in ASGI application",
        "Traceback (most recent call last):",
        '  File "starlette/_exception_handler.py", line 42, in wrapped_app',
        "    await app(scope, receive, sender)",
    ]
    two = [line.replace("line 42", "line 53") for line in one]
    with engine.open("a", encoding="utf-8") as handle:
        handle.write("\n".join(one + two) + "\n")
    await forwarder._collect_all()
    with engine.open("a", encoding="utf-8") as handle:
        handle.write("ERROR 10-03 23:24:34 [server.py:1] Exception in ASGI application\n")
    await forwarder._collect_all()

    sent = sorted(
        (ts, text) for labels, entries in loki.pushes if labels["source"] == "engine" for ts, text in entries
    )
    assert [text for _, text in sent] == [*one, *two, one[0]]
    stamps = [ts for ts, _ in sent]
    assert len(set(stamps)) == len(stamps), "no two lines of a file share a time"


# ── only the log files themselves ────────────────────────────────────────


def _link(link: Path, target: Path, *, directory: bool = False) -> None:
    try:
        link.symlink_to(target, target_is_directory=directory)
    except (OSError, NotImplementedError):  # pragma: no cover - needs privilege
        pytest.skip("this platform will not create the symlink")


async def test_a_link_among_the_logs_is_not_read(serve_dir: Path, tmp_path: Path) -> None:
    """The container writes into the session folder too; a name there may lead anywhere on the machine."""
    outside = tmp_path.parent / f"{tmp_path.name}-outside.txt"
    outside.write_text(_entry("not a log line") + "\n", encoding="utf-8")
    loki = _Loki()
    forwarder = _forwarder(tmp_path, loki)
    (serve_dir / REPLICA_FILE).write_text(_entry("first") + "\n", encoding="utf-8")
    await forwarder._collect_all()  # the first pass

    _link(serve_dir / REPLICA_FILE.replace(".log", "x.log"), outside)  # appears while watching
    with (serve_dir / REPLICA_FILE).open("a", encoding="utf-8") as handle:
        handle.write(_entry("second") + "\n")
    await forwarder._collect_all()

    assert any("second" in line for line in loki.lines)
    assert not any("not a log line" in line for line in loki.lines)
    outside.unlink()


async def test_a_serve_folder_leading_out_of_the_session_folder_is_not_followed(tmp_path: Path) -> None:
    session_dir = tmp_path / "ray"
    elsewhere = tmp_path / "elsewhere" / "logs" / "serve"
    elsewhere.mkdir(parents=True)
    (elsewhere / REPLICA_FILE).write_text(_entry("a") + "\n", encoding="utf-8")
    session_dir.mkdir()
    _link(session_dir / "session_latest", tmp_path / "elsewhere", directory=True)

    forwarder = RayServeLogForwarder(loki=_Loki(), host="192.0.2.71", session_dir=str(session_dir))

    assert forwarder._serve_log_dir() is None


async def test_a_file_swapped_after_it_was_looked_at_is_not_read(serve_dir: Path, tmp_path: Path) -> None:
    log_file = serve_dir / REPLICA_FILE
    log_file.write_text(_entry("first") + "\n", encoding="utf-8")
    key = RayServeLogForwarder._identity(log_file)
    log_file.unlink()
    log_file.write_text(_entry("another") + "\n", encoding="utf-8")
    if RayServeLogForwarder._identity(log_file) == key:  # pragma: no cover - the file system reused the inode
        pytest.skip("the new file got the same inode")

    with pytest.raises(OSError):
        RayServeLogForwarder._read_from(log_file, 0, 1024, key)


async def test_a_hard_link_to_a_file_elsewhere_is_not_read(serve_dir: Path, tmp_path: Path) -> None:
    """A second name for a file outside the session folder is not a log file of its own."""
    outside = tmp_path.parent / f"{tmp_path.name}-outside-hard.txt"
    outside.write_text(_entry("not a log line") + "\n", encoding="utf-8")
    loki = _Loki()
    forwarder = _forwarder(tmp_path, loki)
    (serve_dir / REPLICA_FILE).write_text(_entry("first") + "\n", encoding="utf-8")
    await forwarder._collect_all()  # the first pass

    try:
        os.link(outside, serve_dir / REPLICA_FILE.replace(".log", "x.log"))  # appears while watching
    except (OSError, NotImplementedError):  # pragma: no cover - no hard links here
        outside.unlink()
        pytest.skip("this file system will not create the hard link")
    with (serve_dir / REPLICA_FILE).open("a", encoding="utf-8") as handle:
        handle.write(_entry("second") + "\n")
    await forwarder._collect_all()

    assert any("second" in line for line in loki.lines)
    assert not any("not a log line" in line for line in loki.lines)
    (serve_dir / REPLICA_FILE.replace(".log", "x.log")).unlink()
    outside.unlink()


async def test_a_folder_swapped_for_a_link_after_the_folder_check_is_not_followed(tmp_path: Path) -> None:
    """The folder check runs once a pass; the read itself checks where the opened file lies."""
    session_dir = tmp_path / "ray"
    (session_dir / "session_1" / "logs").mkdir(parents=True)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / REPLICA_FILE).write_text(_entry("not a log line") + "\n", encoding="utf-8")
    # ``serve`` replaced by a link after the forwarder found it inside the session folder.
    _link(session_dir / "session_1" / "logs" / "serve", elsewhere, directory=True)
    path = session_dir / "session_1" / "logs" / "serve" / REPLICA_FILE
    key = RayServeLogForwarder._identity(path)
    assert key is not None  # the file itself is regular: only its folder leads out

    with pytest.raises(OSError):
        RayServeLogForwarder._read_from(path, 0, 1024, key, session_dir)
    assert RayServeLogForwarder._read_from(path, 0, 1024, key, elsewhere), "read where it really lies"


@pytest.mark.skipif(not hasattr(os, "O_PATH") or not hasattr(os, "mkfifo"), reason="Linux: O_PATH handles")
def test_a_special_file_is_looked_at_but_never_opened_to_read(
    serve_dir: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Opening a device can act by itself (a watchdog arms); one swapped in after the lstat is never opened."""
    special = serve_dir / REPLICA_FILE
    os.mkfifo(special)
    opened: list[tuple[str, int]] = []
    real_open = os.open

    def spy(name: object, flags: int, *args: object, **kwargs: object) -> int:
        opened.append((os.fspath(name), flags))  # type: ignore[arg-type]
        return real_open(name, flags, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(os, "open", spy)
    with pytest.raises(OSError):
        ray_log_forwarder._open_regular(special, None, serve_dir.parents[2])

    assert opened, "the file was looked at"
    assert all(flags & os.O_PATH for _, flags in opened), opened
