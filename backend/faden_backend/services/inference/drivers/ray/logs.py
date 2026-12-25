"""A Ray deployment's logs, read from Loki, in the driver-neutral contract (Phase 6, WI-2).

The agents ship everything to Loki as it is written (``ray_log_forwarder``,
through this backend, never dropping a line: the log on disk is their queue),
so a page is one query here. It used to be a command to a machine that
tailed files on demand, with a Loki read in front that ignored which source
and machine the page asked for. Now the choice is the query:

* ``all`` -- everything the deployment wrote, its copies and its engine,
  in one stream (the default: nothing is hidden behind a choice);
* ``serve_replica`` -- Serve's log of the replicas;
* ``engine`` -- what vLLM's engine printed, where a failed start's root cause
  is (``{source="engine"}``);
* ``agent`` -- the machines' agents.

and a machine narrows it by the ``host`` label the agents ship under. Every
line says which stream and machine it came from, so a page can filter them.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from faden_backend.db.models.inference import InferenceDeployment
from faden_backend.services.inference.observability import (
    LogLine,
    LogPage,
    LogSource,
)

log = logging.getLogger(__name__)

_MAX_TAIL = 5000
#: How far back a page looks. A deployment that failed this morning is still
#: worth reading this afternoon; the tail keeps the page small.
_WINDOW = timedelta(hours=24)
#: An exception's last line, after Ray's and vLLM's process prefixes:
#: ``(EngineCore pid=13728) ValueError: There is no module ...``.
_PREFIXES = re.compile(r"^(?:\([A-Za-z_][\w:.-]* pid=\d+(?:, ip=[\d.]+)?\)\s*)+")
_EXCEPTION = re.compile(r"^(?P<cause>[A-Za-z_][\w.]*(?:Error|Exception)\b(?::\s.*)?)$")
#: vLLM saying the engine did not come up (``core.py``), or Serve summing it up.
START_FAILED = re.compile(r"EngineCore failed to start|Engine core initialization failed")
#: vLLM's own line, which its traceback follows (``core.py``: ``logger.exception``).
_CORE_START_FAILED = re.compile(r"EngineCore failed to start")
#: How long after that line its traceback still counts as that start's.
_TRACEBACK_SEC = 30.0
#: Failures that can pass on another attempt: memory a stopping copy still
#: holds, a busy device or fabric, time running out. Anything else -- an
#: unsupported model, weights the engine cannot load, a bad setting -- comes
#: back on every attempt, each of which loads the whole model again.
_TRANSIENT = re.compile(
    r"out of memory|OutOfMemory|Free memory on device|CUDA error|NCCL|timed? ?out|Timeout|"
    r"ConnectionError|Connection refused|temporarily",
    re.IGNORECASE,
)


def _escape_label(value: str) -> str:
    """Make a value safe inside a LogQL double-quoted matcher.

    These come from our own records (an app name, a Ray replica id, a host),
    but a stray quote would turn a selector into a syntax error at best.
    """
    return value.replace("\\", "\\\\").replace('"', '\\"')


def log_selector(
    source: LogSource, *, app_name: str, hosts: list[str], replica_id: str | None = None,
) -> str:
    """The LogQL stream selector for one page."""
    matchers: list[str]
    if source == LogSource.AGENT:
        matchers = ['job="node-agent"']
    else:
        matchers = ['job="ray-serve"', f'app="{_escape_label(app_name)}"']
        # Streams shipped before the source label existed are the replica's.
        if source == LogSource.ENGINE:
            matchers.append('source="engine"')
        elif source != LogSource.ALL:
            matchers.append('source!="engine"')
        if replica_id:
            matchers.append(f'replica="{_escape_label(replica_id)}"')
    if len(hosts) == 1:
        matchers.append(f'host="{_escape_label(hosts[0])}"')
    elif hosts:
        matchers.append('host=~"' + "|".join(_escape_label(re.escape(host)) for host in hosts) + '"')
    return "{" + ", ".join(matchers) + "}"


async def _query(selector: str, *, limit: int, start: datetime) -> dict[str, Any]:
    """One ``query_range``, newest first. Raises when Loki cannot be asked."""
    from faden_backend.web.api.logs.views import _request_loki_json  # noqa: PLC0415

    now = datetime.now(tz=UTC)
    return await _request_loki_json(
        "/loki/api/v1/query_range",
        params={
            "query": selector,
            "start": str(int(start.timestamp() * 1_000_000_000)),
            "end": str(int(now.timestamp() * 1_000_000_000)),
            "limit": str(limit),
            "direction": "BACKWARD",
        },
        timeout=5.0,
    )


class RayLogReader:
    """A page of a deployment's logs from Loki."""

    async def read(
        self,
        deployment: InferenceDeployment,
        *,
        source: LogSource,
        app_name: str,
        hosts: list[str],
        replica_id: str | None = None,
        tail: int = 200,
    ) -> LogPage:
        """The last *tail* lines of *source* for *deployment*, on *hosts* (all of the cluster's by default)."""
        tail = max(1, min(int(tail or 200), _MAX_TAIL))
        if source == LogSource.RUNTIME_CONTAINER:
            source = LogSource.SERVE_REPLICA  # the old name for the same page
        selector = log_selector(source, app_name=app_name, hosts=hosts, replica_id=replica_id)
        try:
            payload = await _query(selector, limit=tail, start=datetime.now(tz=UTC) - _WINDOW)
        except Exception as exc:  # noqa: BLE001 - a log read never fails a request
            log.warning("Log read for deployment %s failed: %s", deployment.id, exc)
            return LogPage(source=source, replica_id=replica_id, detail=f"Loki could not be asked: {exc}")
        lines = _lines_from_loki(payload)
        return LogPage(
            source=source,
            replica_id=replica_id,
            # Oldest first: Loki answers newest-first for a BACKWARD query,
            # and a log panel reads downwards.
            lines=lines[-tail:],
            truncated=len(lines) >= tail,
            detail=None if lines else "nothing logged here in the last 24 hours",
        )


@dataclass(frozen=True)
class EngineFailure:
    """The last exception vLLM's engine printed, and what it means for another attempt."""

    #: ``ValueError: ... (on 192.0.2.71)``.
    cause: str
    #: The engine said it did not start (not an exception it lived through).
    start_failed: bool
    #: *cause* is the failed start's own: the exception in the traceback vLLM
    #: printed with "EngineCore failed to start", on the same machine. Otherwise
    #: it is only the engine's last exception, which may be a request's: vLLM
    #: prints those the same way (a lab cluster, 23 Dec 2026: a chat's "System
    #: message must be at the beginning" read as the reason a copy did not start).
    own_cause: bool = True

    @property
    def recurs(self) -> bool:
        """Would another attempt fail the same way? Only a start's own failure that is not transient."""
        return self.start_failed and self.own_cause and not _TRANSIENT.search(self.cause)


async def engine_root_cause(app_name: str, *, after: datetime | None = None) -> EngineFailure | None:
    """The last exception vLLM's engine printed for *app_name* since *after* (the last hour when not given).

    When a replica fails to start, Serve only reports "Engine core
    initialization failed. See root cause above" -- the root cause is in the
    engine's own output, which the agents ship as ``source="engine"``.
    ``None`` when there is none to be found (or Loki cannot be asked): the
    caller keeps what Serve said. Only lines after *after* count, so an
    earlier run's failure is never taken for this one's.
    """
    selector = log_selector(LogSource.ENGINE, app_name=app_name, hosts=[])
    start = after or datetime.now(tz=UTC) - timedelta(hours=1)
    try:
        payload = await _query(
            f'{selector} |~ "(?i)(error|exception|failed to start|initialization failed)"',
            limit=400,
            start=start,
        )
    except Exception:  # noqa: BLE001 - the cause is a nicety on top of Serve's message
        log.debug("Engine root cause for %s not read", app_name, exc_info=True)
        return None
    lines = [line for line in _lines_from_loki(payload) if line.ts is None or line.ts >= start]
    start_failed = any(START_FAILED.search(line.message) for line in lines)

    def cause_of(line: LogLine) -> str | None:
        match = _EXCEPTION.match(_PREFIXES.sub("", line.message).strip())
        # Serve's own summary is not the cause it points at.
        if not match or START_FAILED.search(match.group("cause")):
            return None
        return f"{match.group('cause')} (on {line.host})" if line.host else match.group("cause")

    # vLLM logs "EngineCore failed to start." and then its traceback: that
    # start's cause is the first exception after the last such line, on the
    # same machine and within moments -- not one the engine printed earlier
    # and lived through, nor a request's error on another copy.
    marks = [i for i, line in enumerate(lines) if _CORE_START_FAILED.search(line.message)]
    if marks:
        mark = lines[marks[-1]]
        for line in lines[marks[-1] + 1:]:
            late = line.ts is not None and mark.ts is not None and (line.ts - mark.ts).total_seconds()
            if late and late > _TRACEBACK_SEC:
                break
            if line.host == mark.host and (cause := cause_of(line)):
                return EngineFailure(cause=cause, start_failed=True)
    # No traceback of a failed start: the last exception is a hint for the
    # operator, never the reason a start failed (``EngineFailure.own_cause``).
    for line in reversed(lines):
        if cause := cause_of(line):
            return EngineFailure(cause=cause, start_failed=start_failed, own_cause=False)
    return None


def _lines_from_loki(payload: dict[str, Any]) -> list[LogLine]:
    """Normalise a Loki ``query_range`` body into log lines, oldest first.

    Each entry is ``[<nanoseconds as a string>, <line>]``. The line is JSON
    when it came from a Serve replica -- the compiler asks for JSON encoding
    -- so the level and message are read from fields rather than parsed out
    of formatted text. Anything else ships as-is rather than being dropped.
    """
    result = ((payload or {}).get("data") or {}).get("result") or []
    out: list[LogLine] = []
    for stream in result:
        if not isinstance(stream, dict):
            continue
        labels = stream.get("stream") or {}
        # Every query here is BACKWARD: a stream's values come newest first,
        # and lines that share a timestamp in the order opposite to how they
        # were written. Read forwards, the sort below keeps that order -- a
        # traceback no longer reads upside down.
        for value in reversed(stream.get("values") or []):
            if not isinstance(value, (list, tuple)) or len(value) < 2:
                continue
            raw_ts, raw_line = value[0], value[1]
            try:
                ts = datetime.fromtimestamp(int(raw_ts) / 1_000_000_000, tz=UTC)
            except (ValueError, TypeError, OverflowError):
                ts = datetime.now(tz=UTC)

            level = str(labels.get("level") or "").upper() or None
            if level == "UNKNOWN":
                level = None
            message = str(raw_line)
            stripped = message.lstrip()
            if stripped.startswith("{"):
                try:
                    doc = json.loads(stripped)
                except (json.JSONDecodeError, ValueError):
                    doc = None
                if isinstance(doc, dict):
                    message = str(doc.get("message") or message)
                    level = str(doc.get("levelname") or level or "").upper() or None
            source = labels.get("source") or ("agent" if labels.get("job") == "node-agent" else "replica")
            out.append(LogLine(ts=ts, level=level, message=message, host=labels.get("host"), source=source))
    out.sort(key=lambda line: line.ts)
    return out
