"""The live steps of a running request: the backend's half of the gateway's ``trace_live.py``.

A console that watches a trace opens the live route (``web/api/admin/observability/views.py``). ``follow``
subscribes to the trace's channel, asks every gateway worker to watch the trace (``WATCH_CHANNEL``), renews
that watch while the stream is open, and passes on what the worker that runs the request publishes: a
snapshot of its steps, each change, and the stored steps when it ends. When nobody stops watching, the watch
ends on its own after the gateway's 60 seconds.

Each event names the request's tenant and user. ``follow`` passes an event on only when *may_see* accepts it,
and passes neither name on (ASVS 5.0 V8.2.2). Steps are checked again against the step contract
(``TraceStepDTO``, ASVS 5.0 V2.2.1); an event that breaks it is dropped.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

from pydantic import TypeAdapter, ValidationError

from faden_backend.web.api.admin.observability.schema import TraceStepDTO

logger = logging.getLogger(__name__)

#: Where a watch is asked for; the gateway's ``trace_live.WATCH_CHANNEL``.
WATCH_CHANNEL = "faden:trace:watch"
#: A trace id as the gateway makes them; the gateway's ``trace_live.TRACE_ID``.
TRACE_ID = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
#: How often an open stream renews its watch (the gateway keeps one for 60 seconds).
RENEW_SEC = 20.0
#: How long a stream waits for the first event before it says the request is not running.
FIRST_EVENT_SEC = 5.0
#: A comment line keeps the connection open through proxies while nothing happens.
PING_SEC = 15.0
#: How often an open stream checks its caller again (as the log tail does).
RECHECK_SEC = 60.0
#: Events waiting for a slow browser, at most; past that the stream ends with ``too_slow``.
QUEUE_MAX = 256
#: Open live streams per person, and per backend worker.
MAX_PER_PERSON = 3
MAX_PER_WORKER = 50

_STEPS = TypeAdapter(list[TraceStepDTO])
_TOO_SLOW = object()


def channel(trace_id: str) -> str:
    """The channel a watched trace's events arrive on; the gateway's ``trace_live.channel``."""
    return f"faden:trace:{trace_id}"


def passed_on(raw: Any, may_see: Callable[[dict[str, Any]], bool]) -> tuple[str, dict[str, Any]] | None:
    """An event from the gateway as the browser gets it; ``None`` when it may not or cannot be passed on."""
    try:
        event = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(event, dict) or event.get("type") not in {"snapshot", "step", "done"}:
        return None
    if not may_see(event):
        return None
    out: dict[str, Any] = {}
    elapsed = event.get("elapsed_ms")
    if isinstance(elapsed, int) and not isinstance(elapsed, bool) and elapsed >= 0:
        out["elapsed_ms"] = elapsed
    try:
        if event["type"] == "step":
            out["step"] = TraceStepDTO.model_validate(event.get("step")).model_dump(mode="json")
        else:
            out["steps"] = [s.model_dump(mode="json") for s in _STEPS.validate_python(event.get("steps"))]
    except ValidationError:
        logger.warning("A live trace event broke the step contract and was dropped")
        return None
    return event["type"], out


class LiveTraces:
    """Live streams of this backend worker: the Redis connection, and how many are open."""

    def __init__(self, redis: Any | None) -> None:
        self._redis = redis
        self._open: Counter[str] = Counter()

    @property
    def enabled(self) -> bool:
        """Whether live traces work here: only with Redis."""
        return self._redis is not None

    def admit(self, person: str) -> bool:
        """Count one more open stream for *person*, unless a limit is reached."""
        if self._open[person] >= MAX_PER_PERSON or sum(self._open.values()) >= MAX_PER_WORKER:
            return False
        self._open[person] += 1
        return True

    def release(self, person: str) -> None:
        """Count one stream of *person* less: it closed."""
        self._open[person] -= 1
        if self._open[person] <= 0:
            del self._open[person]

    async def close(self) -> None:
        """Close the Redis connection, at shutdown."""
        if self._redis is not None:
            with contextlib.suppress(Exception):
                await self._redis.aclose()

    async def follow(
        self,
        trace_id: str,
        *,
        may_see: Callable[[dict[str, Any]], bool],
        still_allowed: Callable[[], Awaitable[bool]],
    ) -> AsyncIterator[tuple[str, dict[str, Any]]]:
        """The events of *trace_id* as the browser gets them, until the request ends or the stream must stop.

        Besides the gateway's events: ``ping`` while nothing happens, ``not_running`` when no event came in
        ``FIRST_EVENT_SEC`` (the request ended already, runs nowhere, or is not the caller's), ``too_slow``
        when the browser fell behind, and ``ended`` when *still_allowed* says the caller may no longer watch.
        """
        assert self._redis is not None  # noqa: S101
        loop = asyncio.get_running_loop()
        pubsub = self._redis.pubsub()
        await pubsub.subscribe(channel(trace_id))
        queue: asyncio.Queue[Any] = asyncio.Queue(maxsize=QUEUE_MAX)
        reader = asyncio.create_task(_read(pubsub, queue), name="live_trace_read")
        try:
            await self._watch(trace_id)
            due = _Timers(loop.time())
            seen = False
            while True:
                try:
                    item = await asyncio.wait_for(queue.get(), timeout=due.wait(loop.time(), seen=seen))
                except TimeoutError:
                    item = None
                now = loop.time()
                if due.recheck(now) and not await still_allowed():
                    yield "ended", {}
                    return
                if due.renew(now):
                    await self._watch(trace_id)
                if item is _TOO_SLOW:
                    yield "too_slow", {}
                    return
                event = passed_on(item, may_see) if item is not None else None
                if event is not None:
                    seen = True
                    due.pinged(now)
                    yield event
                    if event[0] == "done":
                        return
                elif not seen and now >= due.first_by:
                    yield "not_running", {}
                    return
                elif due.ping(now):
                    yield "ping", {}
        finally:
            reader.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await reader
            with contextlib.suppress(Exception):
                await pubsub.unsubscribe()
                await pubsub.aclose()

    async def _watch(self, trace_id: str) -> None:
        assert self._redis is not None  # noqa: S101
        await self._redis.publish(WATCH_CHANNEL, json.dumps({"op": "watch", "trace_id": trace_id}))


class _Timers:
    """When a stream renews its watch, checks its caller, pings, and stops waiting for a first event."""

    def __init__(self, now: float) -> None:
        self.renew_at = now + RENEW_SEC
        self.recheck_at = now + RECHECK_SEC
        self.ping_at = now + PING_SEC
        self.first_by = now + FIRST_EVENT_SEC

    def wait(self, now: float, *, seen: bool) -> float:
        nxt = min(self.renew_at, self.recheck_at, self.ping_at, self.ping_at if seen else self.first_by)
        return max(0.05, nxt - now)

    def renew(self, now: float) -> bool:
        if now < self.renew_at:
            return False
        self.renew_at = now + RENEW_SEC
        return True

    def recheck(self, now: float) -> bool:
        if now < self.recheck_at:
            return False
        self.recheck_at = now + RECHECK_SEC
        return True

    def ping(self, now: float) -> bool:
        if now < self.ping_at:
            return False
        self.ping_at = now + PING_SEC
        return True

    def pinged(self, now: float) -> None:
        self.ping_at = now + PING_SEC


async def _read(pubsub: Any, queue: asyncio.Queue[Any]) -> None:
    """Move what arrives on *pubsub* into *queue*; when it is full, leave only ``_TOO_SLOW`` in it."""
    while True:
        message = await pubsub.get_message(ignore_subscribe_messages=True, timeout=1.0)
        if message is None or message.get("type") != "message":
            continue
        try:
            queue.put_nowait(message.get("data"))
        except asyncio.QueueFull:
            while not queue.empty():
                queue.get_nowait()
            queue.put_nowait(_TOO_SLOW)
            return
