"""Live steps of a running request, for a console that watches its trace.

Nothing is published for a request nobody watches. The backend's live route sends a watch for one trace on
``WATCH_CHANNEL``. Every worker keeps it for ``WATCH_TTL`` seconds unless it is renewed, and the worker that
runs that trace publishes on ``channel(trace_id)``: a snapshot of its steps, then each change, then the stored
steps when the request ends. Unwatched, a change costs a dict lookup.

An event holds what the request log stores (``trace_steps``: the attribute allow-list, ASVS 5.0 V16.2.5), plus
the request's tenant and user, so that the backend can check who may see it (ASVS 5.0 V8.2.2). The backend
passes neither on. Publishing never waits inside the request: events go through a bounded queue. When it is
full, the trace is sent whole again with its next change, and ``dropped`` counts the events lost.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import time
import weakref
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from faden_gateway.services.gateway.trace_steps import TraceRecorder

logger = logging.getLogger(__name__)

#: Where the backend asks for a trace: ``{"op": "watch" | "unwatch", "trace_id": ...}``.
WATCH_CHANNEL = "faden:trace:watch"
#: How long a watch lasts without renewal; the backend renews it while its stream is open.
WATCH_TTL = 60.0
#: Events waiting to be published, at most.
QUEUE_MAX = 256
#: A trace id as the gateway makes them: a Langfuse trace id, or the request id.
TRACE_ID = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
#: Past this many entries, expired watches and ended requests are swept out.
_SWEEP_AT = 256


def channel(trace_id: str) -> str:
    """The channel a watched trace's events go to."""
    return f"faden:trace:{trace_id}"


@dataclass
class _Running:
    recorder: weakref.ReferenceType[TraceRecorder]
    tenant_id: str
    user_id: str


class TraceLive:
    """This worker's watchable requests, and the traces the console watches."""

    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._redis: Any | None = None
        self._watched: dict[str, float] = {}
        self._running: dict[str, _Running] = {}
        self._resend: set[str] = set()
        self._queue: asyncio.Queue[tuple[str, str]] | None = None
        self._tasks: list[asyncio.Task[None]] = []
        self.dropped = 0

    @property
    def enabled(self) -> bool:
        """Whether watches can arrive: only with Redis."""
        return self._redis is not None

    async def start(self, redis: Any | None) -> None:
        """Listen for watches and publish events (with Redis; without it, nothing is watchable)."""
        self._redis = redis
        if redis is None:
            return
        self._queue = asyncio.Queue(maxsize=QUEUE_MAX)
        ready = asyncio.Event()
        self._tasks = [
            asyncio.create_task(self._listen(ready), name="trace_live_listen"),
            asyncio.create_task(self._publish(), name="trace_live_publish"),
        ]
        await asyncio.wait_for(ready.wait(), timeout=5)

    async def stop(self) -> None:
        for task in self._tasks:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self._tasks = []
        self._redis = None
        self._queue = None
        self._watched.clear()
        self._running.clear()
        self._resend.clear()

    def register(
        self, trace_id: str | None, recorder: TraceRecorder, *, tenant_id: str, user_id: str,
    ) -> None:
        """Make *recorder*'s request watchable under *trace_id* until it ends."""
        if self._redis is None or not trace_id or not TRACE_ID.fullmatch(trace_id):
            return
        if len(self._running) > _SWEEP_AT:
            self._running = {t: r for t, r in self._running.items() if r.recorder() is not None}
        earlier = self._running.get(trace_id)
        if earlier is not None and earlier.recorder() is not None:
            # A client picks its request id (x-request-id), and the trace id follows it: a second request
            # under a running one's id is not watchable, so it cannot take over that request's live view
            # or the names its events carry (ASVS 5.0 V8.2.2).
            return
        running = _Running(weakref.ref(recorder), str(tenant_id), str(user_id))
        self._running[trace_id] = running
        recorder.watcher = lambda rec, step_id: self._changed(trace_id, running, rec, step_id)
        if self._watching(trace_id):
            self._send_whole(trace_id, "snapshot")

    def watch(self, trace_id: str) -> None:
        """Watch *trace_id* for ``WATCH_TTL`` seconds; the worker running that request sends a snapshot."""
        now = self._clock()
        if len(self._watched) > _SWEEP_AT:
            self._watched = {t: until for t, until in self._watched.items() if until >= now}
        self._watched[trace_id] = now + WATCH_TTL
        if trace_id in self._running:
            self._send_whole(trace_id, "snapshot")

    def unwatch(self, trace_id: str) -> None:
        self._watched.pop(trace_id, None)

    def _watching(self, trace_id: str) -> bool:
        until = self._watched.get(trace_id)
        if until is None:
            return False
        if until < self._clock():
            del self._watched[trace_id]
            return False
        return True

    def _changed(
        self, trace_id: str, running: _Running, recorder: TraceRecorder, step_id: str | None,
    ) -> None:
        # *running* is this recorder's own entry, bound at register: its events name its own tenant and user.
        if step_id is None:
            # The request ended: its stored steps go out once, and the trace is no longer watchable here.
            if self._running.get(trace_id) is running:
                del self._running[trace_id]
            recorder.watcher = None
            if self._watching(trace_id):
                self._put(trace_id, self._event("done", running, recorder, steps=recorder.stored()))
            self._resend.discard(trace_id)
            return
        if not self._watching(trace_id):
            return
        if trace_id in self._resend:
            self._send_whole(trace_id, "snapshot")
            return
        step = recorder.stored_step(step_id)
        if step is not None:
            self._put(trace_id, self._event("step", running, recorder, step=step))

    def _send_whole(self, trace_id: str, kind: str) -> None:
        running = self._running.get(trace_id)
        recorder = running.recorder() if running is not None else None
        if running is None or recorder is None:
            return
        if self._put(trace_id, self._event(kind, running, recorder, steps=recorder.stored())):
            self._resend.discard(trace_id)

    @staticmethod
    def _event(kind: str, running: _Running, recorder: TraceRecorder, **body: Any) -> dict[str, Any]:
        return {
            "type": kind, "tenant_id": running.tenant_id, "user_id": running.user_id,
            "elapsed_ms": recorder.elapsed_ms(), **body,
        }

    def _put(self, trace_id: str, event: dict[str, Any]) -> bool:
        if self._queue is None:
            return False
        try:
            self._queue.put_nowait((trace_id, json.dumps(event, separators=(",", ":"))))
        except asyncio.QueueFull:
            self.dropped += 1
            self._resend.add(trace_id)
            return False
        return True

    def _on_watch_message(self, data: Any) -> None:
        try:
            msg = json.loads(data)
        except (TypeError, ValueError):
            return
        if not isinstance(msg, dict):
            return
        trace_id = msg.get("trace_id")
        if not isinstance(trace_id, str) or not TRACE_ID.fullmatch(trace_id):
            return
        if msg.get("op") == "watch":
            self.watch(trace_id)
        elif msg.get("op") == "unwatch":
            self.unwatch(trace_id)

    async def _listen(self, ready: asyncio.Event) -> None:
        assert self._redis is not None  # noqa: S101
        pubsub = self._redis.pubsub()
        await pubsub.subscribe(WATCH_CHANNEL)
        ready.set()
        try:
            while True:
                message = await pubsub.get_message(ignore_subscribe_messages=True, timeout=1.0)
                if message is None or message.get("type") != "message":
                    continue
                self._on_watch_message(message.get("data"))
        finally:
            with contextlib.suppress(Exception):
                await pubsub.unsubscribe()
                await pubsub.aclose()

    async def _publish(self) -> None:
        assert self._queue is not None  # noqa: S101
        queue = self._queue
        while True:
            trace_id, payload = await queue.get()
            try:
                await self._redis.publish(channel(trace_id), payload)
            except Exception:  # a lost live event; the stored steps stay right
                logger.warning("A live trace event was not published", exc_info=True)


#: This worker's live traces (started in the app's lifespan).
live = TraceLive()
