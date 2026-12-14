"""A report to Sentry names a request's method and address, none of its content."""

import asyncio
import logging
import secrets
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
import sentry_sdk
from fastapi import APIRouter
from fastapi.responses import JSONResponse
from httpx import ASGITransport, AsyncClient
from sentry_sdk.envelope import Envelope
from sentry_sdk.transport import Transport

from faden_backend.settings import settings
from faden_backend.web.application import get_app


class _Kept(Transport):
    """Keeps what would be sent to Sentry, instead of sending it."""

    def __init__(self) -> None:
        super().__init__()
        self.sent: list[tuple[str, str]] = []

    def capture_envelope(self, envelope: Envelope) -> None:
        for item in envelope.items:
            text = item.get_bytes().decode("utf-8", "replace")
            self.sent.append((item.type or "", text))


#: A model server the checks call: a mock answers for it, without a network.
_ENGINE = "https://engine.invalid/v1"


def _answering(status: int) -> httpx.Client:
    """A client whose every call gets *status*."""
    answer = httpx.MockTransport(lambda _request: httpx.Response(status))
    return httpx.Client(transport=answer)


def _check_routes(words: dict[str, str]) -> APIRouter:
    """An answered request, and a failing one that meets every word on its way."""
    router = APIRouter()

    @router.post("/report-check", response_class=JSONResponse)
    def answered(payload: dict[str, str]) -> dict[str, bool]:
        return {"ok": bool(payload)}

    @router.post("/report-check/failed", response_class=JSONResponse)
    def failed(payload: dict[str, str]) -> dict[str, bool]:
        held = words["variable"]
        # The line the server logs for a request names its query.
        path = f"/report-check/failed?q=O'{words['query']}"
        access = logging.getLogger("uvicorn.access")
        access.info('%s - "%s %s HTTP/1.1" %d', "127.0.0.1:1", "POST", path, 500)
        # Calls the service makes: their query stays out of the report too.
        with _answering(200) as call:
            call.get(_ENGINE, params={"key": words["outgoing"]})
        with _answering(401) as call:
            refused = call.get(_ENGINE, params={"key": words["refused"]})
        address = f"{_ENGINE}?key={words['logged']}"
        logging.getLogger("faden.check").error("A call to %s failed", address)
        if held and payload:
            refused.raise_for_status()  # Its error names the whole address.
        return {"ok": False}

    return router


@pytest.fixture
def unset_log_levels() -> Iterator[None]:
    """As in a real start: httpx is on and has no level, so it would log each call."""
    names = (None, "httpx", "uvicorn.access")
    loggers = tuple(logging.getLogger(name) for name in names)
    kept = [(logger.level, logger.disabled) for logger in loggers]
    for logger in loggers:
        logger.setLevel(logging.NOTSET)
        logger.disabled = False
    yield
    for logger, (level, disabled) in zip(loggers, kept, strict=True):
        logger.setLevel(level)
        logger.disabled = disabled


@pytest.mark.usefixtures("unset_log_levels")
def test_a_report_holds_no_body_header_query_or_variable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both an answered and a failed request are reported, without what was sent."""
    # Made now: a report quotes the lines of the code around a failure.
    parts = ("body", "header", "query", "variable", "outgoing", "refused", "logged")
    words = {part: secrets.token_hex(12) for part in parts}
    kept = _Kept()
    options: dict[str, Any] = {}
    init = sentry_sdk.init

    def init_kept(*args: Any, **kwargs: Any) -> Any:
        options.update(kwargs)
        return init(*args, **kwargs, transport=kept)

    monkeypatch.setattr(sentry_sdk, "init", init_kept)
    monkeypatch.setattr(settings, "sentry_dsn", "https://key@reports.invalid/1")
    monkeypatch.setattr(settings, "sentry_sample_rate", 1.0)
    previous = sentry_sdk.get_client()
    try:
        app = get_app()
        app.include_router(_check_routes(words))

        async def send() -> list[int]:
            transport = ASGITransport(app=app, raise_app_exceptions=False)
            client = AsyncClient(transport=transport, base_url="http://test")
            async with client:
                return [
                    (
                        await client.post(
                            path,
                            params={"q": words["query"]},
                            json={"text": words["body"]},
                            headers={"X-Faden-Check": words["header"]},
                        )
                    ).status_code
                    for path in ("/report-check", "/report-check/failed")
                ]

        statuses = asyncio.run(send())
        sentry_sdk.flush()
    finally:
        sentry_sdk.get_global_scope().set_client(previous)

    assert statuses == [200, 500], statuses
    assert options["send_default_pii"] is False
    assert options["max_request_body_size"] == "never"
    assert options["include_local_variables"] is False
    kinds = {kind for kind, _ in kept.sent}
    assert {"event", "transaction"} <= kinds, kinds
    sent = "\n".join(text for _, text in kept.sent)
    assert "HTTPStatusError" in sent
    assert "A call to" in sent, "the logged error goes out, without the query"
    assert "/report-check" in sent, "the address stays"
    assert "engine.invalid" in sent, "the call is reported, without its query"
    for part, word in words.items():
        assert word not in sent, part


def test_without_an_address_nothing_starts(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without an address for reports, nothing is sent to Sentry."""
    calls: list[dict[str, Any]] = []

    def init_counted(*args: Any, **kwargs: Any) -> None:
        calls.append(kwargs)

    monkeypatch.setattr(sentry_sdk, "init", init_counted)
    monkeypatch.setattr(settings, "sentry_dsn", None)
    get_app()
    assert calls == []
