"""The tracing export sends no query of an address, encrypted unless told otherwise.

Only where an administrator sets FADEN_GATEWAY_OPENTELEMETRY_ENDPOINT (web/otlp.py,
ASVS 5.0 V12.3.1). A query can carry a token, a name or a search: random words
stand in for them, as in the error report tests.
"""

from __future__ import annotations

import asyncio
import secrets
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
    InMemorySpanExporter,
)
from opentelemetry.trace import Status, StatusCode

from faden_gateway.settings import settings
from faden_gateway.web import lifespan, otlp


@pytest.mark.parametrize(
    ("endpoint", "insecure", "plain"),
    [
        ("http://127.0.0.1:4317", False, True),
        ("http://[::1]:4317", False, True),
        ("localhost:4317", False, True),
        ("http://collector:4317", False, False),
        ("collector:4317", False, False),
        ("http://10.0.0.5:4317", False, False),
        ("http://collector:4317", True, True),
        ("https://127.0.0.1:4317", True, False),
        ("https://collector:4317", True, False),
    ],
)
def test_the_export_is_encrypted_unless_on_this_machine_or_allowed(
    endpoint: str, insecure: bool, plain: bool,
) -> None:
    """An https:// address always; plain only on loopback or where allowed."""
    assert otlp.plain(endpoint, insecure=insecure) is plain


async def _status(app: FastAPI, path: str) -> int:
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        return (await client.get(path)).status_code


def _text(spans: tuple[ReadableSpan, ...] | list[ReadableSpan]) -> str:
    return repr([
        (
            span.name,
            dict(span.attributes or {}),
            [(event.name, dict(event.attributes or {})) for event in span.events],
            span.status.description,
        )
        for span in spans
    ])


def test_a_span_keeps_no_query() -> None:
    """Of the request's address, of an address in an error, or in its attributes."""
    words = [secrets.token_hex(8) for _ in range(4)]
    kept = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(otlp.WithoutQueries(kept)))
    app = FastAPI()

    @app.get("/look")
    async def look() -> dict[str, bool]:
        return {"ok": True}

    @app.get("/fail")
    async def fail() -> None:
        raise RuntimeError("called http://upstream/x?key=" + words[1])

    FastAPIInstrumentor.instrument_app(app, tracer_provider=provider)
    assert asyncio.run(_status(app, f"/look?q={words[0]}")) == 200
    assert asyncio.run(_status(app, f"/fail?x={words[1]}")) == 500

    tracer = provider.get_tracer("test")
    with tracer.start_as_current_span(f"GET /o?k={words[2]}") as span:
        span.set_attribute("url.full", f"http://other/o?k={words[2]}")
        span.set_attribute("url.query", f"k={words[3]}")
        span.set_attribute("http.target", f"/o?k={words[3]}")
        span.set_status(Status(StatusCode.ERROR, f"failed at /o?k={words[3]}"))

    text = _text(kept.get_finished_spans())
    assert "/look" in text and "exception" in text
    assert "url.query" not in text
    for word in words:
        assert word not in text


def test_a_query_with_an_encoded_space_goes_whole() -> None:
    """The instrumentation decodes ``%20`` into the address: nothing after it stays."""
    words = [secrets.token_hex(8) for _ in range(3)]
    kept = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(otlp.WithoutQueries(kept)))
    app = FastAPI()

    @app.get("/look")
    async def look() -> dict[str, bool]:
        return {"ok": True}

    FastAPIInstrumentor.instrument_app(app, tracer_provider=provider)
    path = f"/look?q=a%20{words[0]}%20b&api-key={words[1]}%09{words[2]}"
    assert asyncio.run(_status(app, path)) == 200
    tracer = provider.get_tracer("test")
    with tracer.start_as_current_span("call") as span:
        span.set_attribute("other.address", f"http://other/o?q=a {words[2]}")
        span.add_event(f"sent /o?k={words[0]}", {"url.full": f"/o?q=x {words[1]}"})

    text = _text(kept.get_finished_spans())
    assert "/look" in text
    for word in words:
        assert word not in text


def test_the_service_sends_its_spans_through_the_filter_encrypted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """To an address on another machine, encrypted, and without queries."""
    word = secrets.token_hex(8)
    made: dict[str, Any] = {}
    providers: list[TracerProvider] = []

    def keep(tracer_provider: TracerProvider) -> None:
        providers.append(tracer_provider)

    class Exporter(InMemorySpanExporter):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__()
            made.update(kwargs, exporter=self)

    def instrumentor() -> SimpleNamespace:
        return SimpleNamespace(
            instrument_app=lambda *_a, **_k: None, instrument=lambda *_a, **_k: None,
        )

    monkeypatch.setattr(settings, "opentelemetry_endpoint", "http://collector:4317")
    monkeypatch.setattr(lifespan, "OTLPSpanExporter", Exporter)
    for name in (
        "FastAPIInstrumentor", "RedisInstrumentor", "SQLAlchemyInstrumentor",
        "AioPikaInstrumentor",
    ):
        monkeypatch.setattr(lifespan, name, instrumentor)
    monkeypatch.setattr(lifespan, "set_tracer_provider", keep)
    app = SimpleNamespace(
        url_path_for=lambda name: f"/{name}",
        state=SimpleNamespace(db_engine=SimpleNamespace(sync_engine=None)),
    )
    lifespan.setup_opentelemetry(app)  # type: ignore[arg-type]

    assert made["insecure"] is False
    with providers[0].get_tracer("test").start_as_current_span("call") as span:
        span.set_attribute("url.full", f"http://other/o?k={word}")
    providers[0].force_flush()
    text = _text(made["exporter"].get_finished_spans())
    assert "http://other/o" in text and word not in text
