"""An agent with no Loki address asks the backend for one.

The one-line install writes no ``FADEN_NODE_AGENT_LOKI_URL``, and an
agent without one forwarded nothing -- both DGX nodes went silent in Loki the
day they were reinstalled that way.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

import httpx
import pytest

from faden_agent.backend_client import BackendClient
from faden_agent import service as service_module


async def _log_sink_with(status: int, body: dict[str, Any] | None = None) -> str | None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/node-files/log-sink"
        assert request.headers["authorization"] == "Bearer cred"
        return httpx.Response(status, json=body or {})

    client = BackendClient.__new__(BackendClient)
    client._client = httpx.AsyncClient(  # type: ignore[attr-defined]
        transport=httpx.MockTransport(handler), base_url="http://backend"
    )
    try:
        return await client.log_sink(credential="cred")
    finally:
        await client._client.aclose()  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_the_backend_names_the_sink() -> None:
    assert await _log_sink_with(200, {"loki_url": "http://192.0.2.220:3100"}) == "http://192.0.2.220:3100"


@pytest.mark.asyncio
async def test_a_backend_with_no_sink_says_so() -> None:
    assert await _log_sink_with(200, {"loki_url": None}) is None


@pytest.mark.asyncio
async def test_an_older_backend_is_no_sink_not_an_error() -> None:
    assert await _log_sink_with(404) is None


@pytest.mark.asyncio
async def test_a_backend_in_trouble_is_retried_not_taken_as_no() -> None:
    with pytest.raises(httpx.HTTPStatusError):
        await _log_sink_with(503)


# ── the discovery loop ───────────────────────────────────────────────────


class _Client:
    def __init__(self, answers: list[Any]) -> None:
        self.answers = answers
        self.asked = 0

    async def log_sink(self, *, credential: str) -> str | None:
        self.asked += 1
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


def _service(answers: list[Any], credential: str | None = "cred") -> Any:
    svc = service_module.NodeAgentService.__new__(service_module.NodeAgentService)
    svc._client = _Client(answers)  # type: ignore[assignment]
    svc._state_store = type("S", (), {"state": type("St", (), {"credential": credential})()})()
    svc._log_tasks = []
    svc.started: list[str] = []  # type: ignore[attr-defined]
    svc._start_log_forwarding = lambda url, runtime: svc.started.append(url)  # type: ignore[method-assign]
    return svc


@pytest.fixture
def no_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    async def instant(_seconds: float) -> None:
        return None

    monkeypatch.setattr(service_module.asyncio, "sleep", instant)


@pytest.mark.asyncio
async def test_forwarding_starts_on_the_backend_s_answer(no_waiting: None) -> None:
    svc = _service(["http://192.0.2.220:3100"])
    await svc._discover_log_sink(runtime=None)
    assert svc.started == ["http://192.0.2.220:3100"]


@pytest.mark.asyncio
async def test_an_unreachable_backend_is_asked_again(no_waiting: None) -> None:
    svc = _service([httpx.ConnectError("down"), httpx.ConnectError("down"), "http://loki:3100"])
    await svc._discover_log_sink(runtime=None)
    assert svc.started == ["http://loki:3100"]
    assert svc._client.asked == 3


@pytest.mark.asyncio
async def test_no_sink_ends_the_search(no_waiting: None) -> None:
    svc = _service([None])
    await svc._discover_log_sink(runtime=None)
    assert svc.started == []
    assert svc._client.asked == 1


@pytest.mark.asyncio
async def test_a_machine_still_joining_waits_for_its_credential(monkeypatch: pytest.MonkeyPatch) -> None:
    svc = _service(["http://loki:3100"], credential=None)
    naps = 0

    async def nap(_seconds: float) -> None:
        nonlocal naps
        naps += 1
        if naps == 2:
            svc._state_store.state.credential = "cred"  # joined meanwhile

    monkeypatch.setattr(service_module.asyncio, "sleep", nap)
    await asyncio.wait_for(svc._discover_log_sink(runtime=None), timeout=5)
    assert svc.started == ["http://loki:3100"]


def test_requests_are_not_logged_line_by_line() -> None:
    """Every Loki push logged a line, which the next push shipped to Loki."""
    import logging

    from faden_agent import __main__ as agent_main

    agent_main._configure_logging("INFO")
    assert not logging.getLogger("httpx").isEnabledFor(logging.INFO)
    assert not logging.getLogger("httpcore").isEnabledFor(logging.INFO)


# ── pushing through the backend (agent 0.1.17) ─────────────────────────────


@pytest.mark.asyncio
async def test_pushes_through_the_backend_carry_the_credential_and_follow_its_address() -> None:
    import httpx

    from faden_agent.log_collector import LogEntry
    from faden_agent.loki_client import LokiClient

    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(204)

    backend = httpx.AsyncClient(base_url="https://192.0.2.61", transport=httpx.MockTransport(handler))
    creds = ["cred-1"]
    loki = LokiClient(loki_url="/api/node-files/logs", labels={"job": "node-agent", "host": "192.0.2.49"},
                      http=backend, credential=lambda: creds[0])
    assert await loki.push([LogEntry(timestamp_ns=time.time_ns(), line="hello", level="info")])
    creds[0] = "cred-2"  # rotated: the next push carries the new one
    assert await loki.push_streams(labels={"container": "c"}, entries=[(time.time_ns(), "x")])
    await loki.close()  # the backend's client is not the Loki client's to close
    assert not backend.is_closed
    assert [str(r.url) for r in seen] == ["https://192.0.2.61/api/node-files/logs/loki/api/v1/push"] * 2
    assert [r.headers["authorization"] for r in seen] == ["Bearer cred-1", "Bearer cred-2"]
    await backend.aclose()


def test_show_does_not_call_a_missing_loki_url_a_fault(monkeypatch: pytest.MonkeyPatch, capsys) -> None:  # type: ignore[no-untyped-def]
    """``faden-agent show`` warned "log forwarding disabled" though the backend says where logs go."""
    from faden_agent import __main__ as agent_main

    monkeypatch.setattr(agent_main, "_effective_env", lambda: {"FADEN_NODE_AGENT_BACKEND_URL": "https://192.0.2.61"})
    monkeypatch.delenv("FADEN_NODE_AGENT_LOKI_URL", raising=False)
    agent_main._show_config()
    out = capsys.readouterr().out
    assert "forwarding disabled" not in out
    assert "Logs go through the backend" in out


# ── a straight address Loki's gate refuses (shared/gate/bearer.conf) ──────────


def _refusing_loki(
    backend_answers: list[str | None],
) -> tuple[Any, list[Any], list[Any], list[int]]:
    """A LokiClient on a straight address whose Loki answers 401, and a backend that answers pushes with 204."""
    from faden_agent.loki_client import LokiClient

    straight: list[httpx.Request] = []
    through: list[httpx.Request] = []
    asked: list[int] = []

    def loki(request: httpx.Request) -> httpx.Response:
        straight.append(request)
        return httpx.Response(401, text="")

    def backend(request: httpx.Request) -> httpx.Response:
        through.append(request)
        return httpx.Response(204)

    async def sink() -> str | None:
        asked.append(1)
        return backend_answers.pop(0) if backend_answers else None

    client = LokiClient(
        loki_url="http://192.0.2.61:3100", labels={"job": "node-agent", "host": "192.0.2.49"},
        backend_sink=sink,
        backend_http=httpx.AsyncClient(base_url="https://192.0.2.61", transport=httpx.MockTransport(backend)),
        backend_credential=lambda: "cred-1",
    )
    client._http = httpx.AsyncClient(transport=httpx.MockTransport(loki))  # Loki's stand-in
    return client, straight, through, asked


@pytest.mark.asyncio
async def test_a_refused_straight_push_goes_through_the_backend_from_then_on() -> None:
    """Machines set up with FADEN_NODE_AGENT_LOKI_URL pushed straight to Loki; its gate now answers 401."""
    from faden_agent.log_collector import LogEntry

    loki, straight, through, asked = _refusing_loki(["/api/node-files/logs"])
    assert await loki.push([LogEntry(timestamp_ns=time.time_ns(), line="hello", level="info")])
    assert await loki.push_streams(labels={"container": "c"}, entries=[(time.time_ns(), "x")])

    assert len(straight) == 1 and asked == [1], "asked once, then the backend's path is kept"
    assert [str(r.url) for r in through] == ["https://192.0.2.61/api/node-files/logs/loki/api/v1/push"] * 2
    assert {r.headers["authorization"] for r in through} == {"Bearer cred-1"}
    await loki.close()


@pytest.mark.asyncio
async def test_a_backend_without_a_push_path_is_not_asked_at_every_push() -> None:
    from faden_agent.log_collector import LogEntry

    loki, straight, through, asked = _refusing_loki([None])
    entry = LogEntry(timestamp_ns=time.time_ns(), line="hello", level="info")
    assert not await loki.push([entry])
    assert not await loki.push([entry]), "refused again; the entries stay where they are read from"
    assert asked == [1] and through == [] and len(straight) == 2
    await loki.close()


@pytest.mark.asyncio
async def test_pushes_refused_at_the_same_time_ask_the_backend_once() -> None:
    from faden_agent.log_collector import LogEntry

    loki, _straight, through, asked = _refusing_loki(["/api/node-files/logs"])
    entry = LogEntry(timestamp_ns=time.time_ns(), line="hello", level="info")
    results = await asyncio.gather(*(loki.push([entry]) for _ in range(4)))
    assert all(results) and asked == [1] and len(through) == 4
    await loki.close()


@pytest.mark.asyncio
async def test_a_client_given_its_http_is_not_taken_for_one_already_moved() -> None:
    """Built with ``http=`` (and a backend to move to), a refused push asks the backend, not the same address."""
    from faden_agent.log_collector import LogEntry
    from faden_agent.loki_client import LokiClient

    straight: list[httpx.Request] = []
    through: list[httpx.Request] = []
    asked: list[int] = []

    async def sink() -> str | None:
        asked.append(1)
        return "/api/node-files/logs"

    given = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: (straight.append(r), httpx.Response(401))[1]))
    backend = httpx.AsyncClient(base_url="https://192.0.2.61",
                                transport=httpx.MockTransport(lambda r: (through.append(r), httpx.Response(204))[1]))
    loki = LokiClient(loki_url="http://192.0.2.61:3100", labels={"job": "node-agent"}, http=given,
                      backend_sink=sink, backend_http=backend, backend_credential=lambda: "cred-1")
    assert await loki.push([LogEntry(timestamp_ns=time.time_ns(), line="hello", level="info")])
    assert asked == [1] and len(straight) == 1 and len(through) == 1
    await loki.close()
    assert not given.is_closed, "the caller's client is the caller's to close"
    await given.aclose()
    await backend.aclose()
