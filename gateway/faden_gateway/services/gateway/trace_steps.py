"""The steps of one request, as the console's trace shows them (``llm_gateway_request_log.steps``).

A recorder per request notes each stage as it starts and ends: what ran, in what order, for how long, and
whether it failed. Only a stage that ran gets a step. A stage that looked and found nothing to do (no skill
matched, no tool was called) is ``skipped`` with a reason code; the console hides those unless asked.

What a step may carry is fixed here, per kind (``ATTRS``): counts, flags, durations and short names, never
the prompt, the answer, a tool's arguments or its result. A kind not listed keeps no attributes, so a new
stage cannot store text by adding one (ASVS 5.0 V16.2.5; values checked against an allow-list, V2.2.1).
Step labels are kept only for the kinds in ``LABELLED`` (a tool's name, as ``llm_tool_call_log`` keeps it).

Recording costs a clock read and a small dict per stage. Nothing is sent anywhere while the request runs,
unless a console watches it live: then ``trace_live.py`` publishes each change, in the stored form.
"""

from __future__ import annotations

import asyncio
import math
import re
import time
from collections.abc import Awaitable, Callable
from types import TracebackType
from typing import Any, Literal, Self, TypeVar

T = TypeVar("T")

Status = Literal["running", "ok", "error", "skipped"]

#: The root step's id: every other step sits under it, as in the console's adapter for older rows.
ROOT = "request"

#: The attributes each kind may keep. Anything else is dropped when the steps are stored.
ATTRS: dict[str, frozenset[str]] = {
    "request": frozenset({"endpoint", "stream", "dropped"}),
    "admission.limit": frozenset(),
    "route.model": frozenset({"model", "routes"}),
    "guard.input": frozenset({"checks"}),
    "session.context": frozenset(),
    "skills": frozenset({"skills"}),
    "tools.catalog": frozenset({"tools"}),
    "pii.scan": frozenset({"entities", "pictures_unchecked"}),
    "route.provider": frozenset({"provider"}),
    "model.call": frozenset({"round", "ttft_ms", "tokens", "retries", "status_code"}),
    "tools.loop": frozenset({"calls", "rounds"}),
    "tool.call": frozenset({"round", "server"}),
    "guard.output": frozenset(),
    "response": frozenset({"status_code", "finish_reason"}),
}

#: The kinds whose label is kept: a name the step brings along, shown as it is.
LABELLED = frozenset({"tool.call"})

#: At most this many steps per request: a tool loop at its round limit stays well under it. Steps past it
#: are counted on the root (``dropped``), not stored.
MAX_STEPS = 200

_MAX_TEXT = 128
_REASON = re.compile(r"^[a-z0-9_.]{1,64}$")


def _value(value: Any) -> str | int | float | bool | None:
    """*value* if it is one a step may keep: a number, a flag, or a short single-line name."""
    if isinstance(value, bool | int):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, str) and value and len(value) <= _MAX_TEXT and value.isprintable():
        return value
    return None


def _reason(code: object) -> str | None:
    """A reason code as stored: lower-case letters, digits, ``_`` and ``.``; anything else becomes ``error``.

    Not only text: an upstream error's ``code`` is the provider's, and some send a number (``400``).
    """
    if code is None:
        return None
    return code if isinstance(code, str) and _REASON.match(code) else "error"


def kept_attrs(kind: str, attrs: dict[str, Any] | None) -> dict[str, Any]:
    """The attributes of *attrs* that *kind* may keep (``ATTRS``), with values a step may hold."""
    allowed = ATTRS.get(kind, frozenset())
    kept: dict[str, Any] = {}
    for key, value in (attrs or {}).items():
        if key in allowed and (checked := _value(value)) is not None:
            kept[key] = checked
    return kept


class _Open:
    """A step being recorded with ``with``: it ends ``ok`` unless set otherwise, or ``error`` on an exception.

    The exception's ``code`` (a ``GatewayError``'s) becomes the reason, when it has one.
    """

    def __init__(self, recorder: TraceRecorder, step_id: str | None) -> None:
        self.recorder = recorder
        self.id = step_id
        self.status: Status = "ok"
        self.reason: str | None = None
        self.attrs: dict[str, Any] = {}

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self, kind: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None,
    ) -> None:
        if self.id is None:
            return
        if isinstance(exc, asyncio.CancelledError | GeneratorExit):
            self.recorder.end(self.id, "error", attrs=self.attrs, reason="interrupted")
        elif exc is not None:
            code = getattr(exc, "code", None)
            reason = code if isinstance(code, str) else "error"
            self.recorder.end(self.id, "error", attrs=self.attrs, reason=reason)
        else:
            self.recorder.end(self.id, self.status, attrs=self.attrs, reason=self.reason)


class TraceRecorder:
    """The steps of one request, recorded as it runs.

    *started* is the request's own start (``time.perf_counter()``): step times count from it.
    """

    def __init__(self, started: float | None = None, *, endpoint: str = "", stream: bool = False) -> None:
        self._t0 = time.perf_counter() if started is None else started
        self._steps: dict[str, dict[str, Any]] = {}
        self._order: list[str] = []
        self._count = 0
        self._dropped = 0
        self._finished = False
        #: Told of each change (the step's id; ``None`` once the request ended), while a console watches.
        self.watcher: Callable[[TraceRecorder, str | None], None] | None = None
        self._add(ROOT, "request", parent=None, started_ms=0, attrs={"endpoint": endpoint, "stream": stream})

    def _ms(self) -> int:
        return max(0, int((time.perf_counter() - self._t0) * 1000))

    def elapsed_ms(self) -> int:
        """Milliseconds since the request started: where a watcher places the steps still running."""
        return self._ms()

    def _changed(self, step_id: str | None) -> None:
        if self.watcher is None:
            return
        try:
            self.watcher(self, step_id)
        except Exception:  # a live view that fails must not fail the request
            self.watcher = None

    def _add(
        self, step_id: str, kind: str, *, parent: str | None, started_ms: int | None,
        status: Status = "running", label: str | None = None, attrs: dict[str, Any] | None = None,
        reason: str | None = None,
    ) -> str | None:
        # The last place is kept for the response step, which says how the request ended.
        if len(self._order) >= (MAX_STEPS if kind == "response" else MAX_STEPS - 1):
            self._dropped += 1
            return None
        self._steps[step_id] = {
            "id": step_id, "kind": kind, "status": status, "parent_id": parent, "started_ms": started_ms,
            "duration_ms": None, "label": label if kind in LABELLED else None,
            "attrs": dict(attrs or {}), "reason": reason,
        }
        self._order.append(step_id)
        self._changed(step_id)
        return step_id

    def _next_id(self) -> str:
        self._count += 1
        return f"s{self._count}"

    def start(
        self, kind: str, *, parent: str | None = ROOT, label: str | None = None,
        attrs: dict[str, Any] | None = None,
    ) -> str | None:
        """Begin a *kind* step under *parent* (by default the root): its id; ``None`` past ``MAX_STEPS``."""
        return self._add(
            self._next_id(), kind, parent=parent, started_ms=self._ms(), label=label, attrs=attrs,
        )

    def end(
        self, step_id: str | None, status: Status = "ok", *, attrs: dict[str, Any] | None = None,
        reason: str | None = None,
    ) -> None:
        """End a running step. A step that already ended, or was never stored, stays as it is."""
        step = self._steps.get(step_id) if step_id is not None else None
        if step is None or step["status"] != "running":
            return
        step["status"] = status
        step["duration_ms"] = self._ms() - step["started_ms"]
        step["attrs"].update(attrs or {})
        step["reason"] = reason
        self._changed(step_id)

    def step(
        self, kind: str, *, parent: str | None = ROOT, label: str | None = None,
        attrs: dict[str, Any] | None = None,
    ) -> _Open:
        """A step recorded around a ``with`` block (see ``_Open``)."""
        return _Open(self, self.start(kind, parent=parent, label=label, attrs=attrs))

    async def timed(self, kind: str, work: Awaitable[T], *, parent: str | None = ROOT) -> T:
        """Await *work* as a *kind* step: for lookups that run side by side, each with its own time."""
        with self.step(kind, parent=parent):
            return await work

    def skip(self, kind: str, reason: str, *, parent: str | None = ROOT) -> None:
        """Note a *kind* stage that had nothing to do, and why (*reason*, a short code)."""
        self._add(self._next_id(), kind, parent=parent, started_ms=None, status="skipped", reason=reason)

    def note(
        self, kind: str, status: Status, *, parent: str | None = ROOT, attrs: dict[str, Any] | None = None,
        reason: str | None = None,
    ) -> None:
        """Note a *kind* step whose time was not recorded (a check that ran while the answer streamed)."""
        self._add(
            self._next_id(), kind, parent=parent, started_ms=None, status=status, attrs=attrs, reason=reason,
        )

    def set(self, step_id: str | None, **attrs: Any) -> None:
        """Add *attrs* to a step, ended or not: what is known only later (a stream's first token)."""
        step = self._steps.get(step_id) if step_id is not None else None
        if step is not None:
            step["attrs"].update(attrs)
            self._changed(step_id)

    def last(self, kind: str) -> str | None:
        """The id of the latest *kind* step, if any."""
        return next((i for i in reversed(self._order) if self._steps[i]["kind"] == kind), None)

    def amend(self, step_id: str | None, *, status: Status | None = None, reason: str | None = None) -> None:
        """Change how an ended step came out, once its result is read (a lookup that found nothing)."""
        step = self._steps.get(step_id) if step_id is not None else None
        if step is None or step["status"] == "running":
            return
        if status is not None:
            step["status"] = status
        if reason is not None:
            step["reason"] = reason
        self._changed(step_id)

    def fail_running(self, reason: str | None) -> None:
        """End every step still running as ``error`` with *reason*: the request stopped there (a refusal)."""
        for step_id in self._order:
            if step_id != ROOT and self._steps[step_id]["status"] == "running":
                self.end(step_id, "error", reason=reason or "error")

    def finish(
        self, *, status_code: int, finish_reason: str | None = None, interrupted: bool = False,
    ) -> list[dict[str, Any]]:
        """End the request: the ``response`` step, the root, and the steps as they are stored.

        A step still running ended with the request without ending itself: ``error``, with ``interrupted``
        when the client left (*interrupted*), else ``unfinished``. Called again, it changes nothing and gives
        the same steps.
        """
        if self._finished:
            return self.stored()
        self._finished = True
        failed = status_code >= 400 or interrupted
        self.fail_running("interrupted" if interrupted else "unfinished")
        self.note(
            "response", "error" if failed else "ok",
            attrs={"status_code": status_code, "finish_reason": finish_reason},
            reason="interrupted" if interrupted else None,
        )
        dropped = {"dropped": self._dropped} if self._dropped else None
        self.end(ROOT, "error" if failed else "ok", attrs=dropped)
        self._changed(None)
        return self.stored()

    def stored(self) -> list[dict[str, Any]]:
        """The steps as the request log keeps them: only allowed attributes, labels and reason codes."""
        return [self._row(self._steps[step_id]) for step_id in self._order]

    def stored_step(self, step_id: str) -> dict[str, Any] | None:
        """One step as :meth:`stored` gives it; ``None`` for an id it does not hold."""
        step = self._steps.get(step_id)
        return self._row(step) if step is not None else None

    @staticmethod
    def _row(step: dict[str, Any]) -> dict[str, Any]:
        row: dict[str, Any] = {"id": step["id"], "kind": step["kind"], "status": step["status"]}
        if step["parent_id"] is not None:
            row["parent_id"] = step["parent_id"]
        if step["started_ms"] is not None:
            row["started_ms"] = step["started_ms"]
        if step["duration_ms"] is not None:
            row["duration_ms"] = step["duration_ms"]
        label = _value(step["label"]) if step["label"] is not None else None
        if isinstance(label, str):
            row["label"] = label
        attrs = kept_attrs(step["kind"], step["attrs"])
        if attrs:
            row["attrs"] = attrs
        reason = _reason(step["reason"])
        if reason is not None:
            row["reason"] = reason
        return row
