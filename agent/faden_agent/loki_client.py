"""Async Loki push client using httpx.

Batches :class:`~log_collector.LogEntry` items and pushes them to
``/loki/api/v1/push`` in the Loki JSON format.  Designed to be
driven by an async loop that calls :meth:`add` for each entry and
:meth:`flush` periodically.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

import httpx

from faden_agent.log_collector import LogEntry

log = logging.getLogger(__name__)


def _utc(ts_ns: int) -> str:
    return datetime.fromtimestamp(ts_ns / 1e9, tz=UTC).isoformat(timespec="seconds")


class LokiClient:
    """Batching Loki push client.

    Parameters
    ----------
    loki_url:
        Base URL of the Loki instance (e.g. ``http://10.0.0.1:3100``).
    labels:
        Static labels applied to every stream pushed.
    verify_tls:
        Whether to verify HTTPS certificates.
    ca_bundle:
        Optional path to a custom CA bundle. When set and ``verify_tls``
        is True, this bundle is used as the trust store.
    http, credential:
        Push through the backend instead (``loki_url`` is then a path on
        it, as ``/api/node-files/log-sink?via=backend`` answers): over the
        agent's own client -- its TLS trust, its move to HTTPS -- with the
        machine credential. The backend forwards to Loki on the server.
    backend_sink, backend_http, backend_credential:
        For a straight address (``FADEN_NODE_AGENT_LOKI_URL``): where to go
        when Loki refuses a push (401 or 403). Loki's gate asks for a token
        only the server holds (shared/gate/bearer.conf), so a machine set up
        with a straight address pushed nothing. ``backend_sink`` asks the
        backend for its push path (``log-sink?via=backend``); the pushes then
        go through the backend as above.
    """

    PUSH_PATH = "/loki/api/v1/push"
    #: How long a backend that offered no push path is left alone before it is asked again.
    MOVE_RETRY_SEC = 300.0
    #: Lines older than this are left out of a push. Loki refuses an entry older than its
    #: ``reject_old_samples_max_age`` (a week by default, which shared/loki/local-config.yaml keeps), and with it
    #: the whole push. The shippers move their positions only when a push is taken (``log_cursors``), so one such
    #: line -- a machine switched off for longer, a position left by an earlier install -- held the shipping back
    #: for good. An hour under the week leaves room for a clock that runs behind the server's.
    MAX_AGE_SEC = 7 * 24 * 3600 - 3600

    def __init__(
        self,
        *,
        loki_url: str,
        labels: dict[str, str],
        verify_tls: bool = True,
        ca_bundle: str | None = None,
        http: httpx.AsyncClient | None = None,
        credential: Callable[[], str | None] | None = None,
        backend_sink: Callable[[], Awaitable[str | None]] | None = None,
        backend_http: httpx.AsyncClient | None = None,
        backend_credential: Callable[[], str | None] | None = None,
    ) -> None:
        self._url = loki_url.rstrip("/") + self.PUSH_PATH
        self._labels = labels
        self._buffer: list[LogEntry] = []
        self._credential = credential
        self._owns_http = http is None
        self._backend_sink = backend_sink
        self._backend_http = backend_http
        self._backend_credential = backend_credential
        self._move_lock = asyncio.Lock()
        self._next_move = 0.0
        self._moved = False
        self._retired: list[httpx.AsyncClient] = []
        if http is not None:
            self._http = http
        else:
            verify: Any = ca_bundle if (verify_tls and ca_bundle) else verify_tls
            self._http = httpx.AsyncClient(
                timeout=10,
                verify=verify,
            )

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        token = self._credential() if self._credential is not None else None
        if token:
            headers["Authorization"] = f"Bearer {token}"
        return headers

    async def close(self) -> None:
        if self._owns_http:
            await self._http.aclose()
        for retired in self._retired:
            await retired.aclose()

    async def _post(self, payload: dict[str, Any]) -> httpx.Response:
        """One push; a straight address that refuses it is left for the backend's, and the push sent again."""
        resp = await self._http.post(self._url, json=payload, headers=self._headers())
        if resp.status_code in {401, 403} and await self._move_to_backend():
            resp = await self._http.post(self._url, json=payload, headers=self._headers())
        return resp

    async def _move_to_backend(self) -> bool:
        """Push through the backend from now on, if it offers that; True when the pushes moved."""
        if self._backend_sink is None or self._backend_http is None:
            return False
        async with self._move_lock:
            if self._moved:
                return True  # another push moved them meanwhile
            if time.monotonic() < self._next_move:
                return False
            self._next_move = time.monotonic() + self.MOVE_RETRY_SEC
            try:
                path = await self._backend_sink()
            except Exception:  # unreachable now: asked again later
                log.debug("Could not ask the backend for its log push path.", exc_info=True)
                return False
            if not path or not path.startswith("/"):
                log.warning("Loki refused a push, and the backend offers no push path of its own.")
                return False
            # Requests still under way on the old client finish; it is closed with this one, if it is ours.
            if self._owns_http:
                self._retired.append(self._http)
            self._http = self._backend_http
            self._credential = self._backend_credential
            self._owns_http = False
            self._url = path.rstrip("/") + self.PUSH_PATH
            self._moved = True
            log.warning("Loki refused a push to its address; logs now go through the backend.")
            return True

    def _recent(self, stamps_ns: list[int], labels: dict[str, str]) -> list[bool]:
        """Which of *stamps_ns* Loki still takes (:attr:`MAX_AGE_SEC`).

        The others are left out, with one warning per push that names the stream and their time range: the
        central log has a gap there, and the lines stay only in the machine's own log until it rotates them.
        """
        oldest = time.time_ns() - self.MAX_AGE_SEC * 1_000_000_000
        keep = [ts >= oldest for ts in stamps_ns]
        if not all(keep):
            left = [ts for ts, ok in zip(stamps_ns, keep, strict=True) if not ok]
            log.warning(
                "Left out %d log lines of %s from %s to %s: Loki takes none older than a week.",
                len(left), labels.get("container") or labels.get("job") or "this machine",
                _utc(min(left)), _utc(max(left)),
            )
        return keep

    async def push(self, entries: list[LogEntry]) -> bool:
        """Push *entries* under the client's labels; True when Loki took them.

        Nothing is kept here: a caller whose push was refused reads the same
        entries again from its source on the next pass (``log_cursors``).
        Lines Loki would refuse as too old are left out, so a push of only
        those counts as taken and the caller's position moves past them.
        """
        recent = self._recent([e.timestamp_ns for e in entries], self._labels)
        entries = [e for e, ok in zip(entries, recent, strict=True) if ok]
        if not entries:
            return True

        # Group entries by level so Loki gets separate streams per level
        streams: dict[str, list[list[str]]] = {}
        for entry in entries:
            streams.setdefault(entry.level, []).append([str(entry.timestamp_ns), entry.line])

        payload: dict[str, Any] = {
            "streams": [
                {
                    "stream": {**self._labels, "level": level},
                    "values": values,
                }
                for level, values in streams.items()
            ],
        }

        try:
            resp = await self._post(payload)
            if resp.status_code in {200, 204}:
                log.debug("Pushed %d log entries to Loki.", len(entries))
                return True
            log.warning(
                "Loki push returned %d: %s",
                resp.status_code,
                resp.text[:200],
            )
            return False
        except httpx.HTTPError as exc:
            log.warning("Loki push failed: %s", exc)
            return False

    async def push_streams(
        self,
        *,
        labels: dict[str, str],
        entries: list[tuple[int, str]],
    ) -> bool:
        """Push a batch of entries with caller-supplied labels.

        Unlike :meth:`add` + :meth:`flush` which use the client's
        static labels, this sends a one-shot push with the given
        labels — useful for container-specific log streams. Lines Loki would
        refuse as too old are left out, as in :meth:`push`.
        """
        recent = self._recent([ts for ts, _ in entries], labels)
        entries = [e for e, ok in zip(entries, recent, strict=True) if ok]
        if not entries:
            return True

        payload: dict[str, Any] = {
            "streams": [
                {
                    "stream": labels,
                    "values": [[str(ts), line] for ts, line in entries],
                }
            ],
        }
        try:
            resp = await self._post(payload)
            if resp.status_code in {200, 204}:
                log.debug(
                    "Pushed %d container log entries to Loki (%s).",
                    len(entries),
                    labels.get("container", "?"),
                )
                return True
            log.warning(
                "Loki push_streams returned %d: %s",
                resp.status_code,
                resp.text[:200],
            )
            return False
        except httpx.HTTPError as exc:
            log.warning("Loki push_streams failed: %s", exc)
            return False
