"""What the tracing export sends, and how (OpenTelemetry; off without an endpoint).

An administrator turns it on with ``FADEN_BACKEND_OPENTELEMETRY_ENDPOINT``. Then:

- The export is encrypted, unless the address is on this machine (loopback) or the
  administrator sets ``FADEN_BACKEND_OPENTELEMETRY_INSECURE=true``. An ``https://``
  address is always encrypted (ASVS 5.0 V12.3.1).
- Spans and their events keep no query of an address, as error reports keep none: a
  query can carry a token, a name or a search.
- Log lines go out from the service's log level up (``FADEN_BACKEND_LOG_LEVEL``), as
  in its own log, and without queries.
"""

from __future__ import annotations

import ipaddress
import re
from collections.abc import Mapping, Sequence
from typing import Any
from urllib.parse import urlsplit

from opentelemetry.sdk._logs import LogRecordProcessor, ReadWriteLogRecord
from opentelemetry.sdk.trace import Event, ReadableSpan
from opentelemetry.sdk.trace.export import SpanExporter, SpanExportResult
from opentelemetry.trace import Link, Status

#: The query of an address in a text, such as a called address or an error message.
QUERY = re.compile(r"\?\S+")
#: Attributes that hold nothing but a query or a fragment.
QUERY_KEYS = frozenset({"http.query", "http.fragment", "url.query", "url.fragment"})
#: Attributes that hold an address. The ASGI instrumentation decodes the query
#: into them, so it can hold spaces: everything from the first ``?`` goes.
ADDRESS_KEYS = frozenset({"http.url", "http.target", "url.full", "url.original"})
#: A text that is an address as a whole (a URL or a path): cut the same way.
ADDRESS = re.compile(r"\A(?:[A-Za-z][A-Za-z0-9+.-]*://|/)")


def plain(endpoint: str, *, insecure: bool) -> bool:
    """Whether the export to *endpoint* may go unencrypted.

    Never to an ``https://`` address. Otherwise only to an address on this
    machine, or where the administrator set *insecure*.
    """
    parts = urlsplit(endpoint if "//" in endpoint else f"//{endpoint}")
    if parts.scheme == "https":
        return False
    if insecure:
        return True
    host = (parts.hostname or "").lower()
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def without_query(value: Any, key: str | None = None) -> Any:
    """*value* with the query of each address in its texts cut off.

    An address attribute (*key* in ``ADDRESS_KEYS``) or a text that is an
    address loses everything from its first ``?``; in other texts each query
    goes up to the next space.
    """
    if isinstance(value, str):
        if key in ADDRESS_KEYS or ADDRESS.match(value):
            return value.split("?", 1)[0]
        return QUERY.sub("", value)
    if isinstance(value, (list, tuple)):
        return type(value)(without_query(item, key) for item in value)
    return value


def _attributes(attributes: Mapping[str, Any] | None) -> dict[str, Any]:
    return {
        key: without_query(value, key)
        for key, value in (attributes or {}).items()
        if key not in QUERY_KEYS
    }


def _span(span: ReadableSpan) -> ReadableSpan:
    status = span.status
    if status.description:
        status = Status(status.status_code, QUERY.sub("", status.description))
    return ReadableSpan(
        name=QUERY.sub("", span.name),
        context=span.context,
        parent=span.parent,
        resource=span.resource,
        attributes=_attributes(span.attributes),
        events=[
            Event(
                QUERY.sub("", event.name),
                _attributes(event.attributes),
                event.timestamp,
            )
            for event in span.events
        ],
        links=[Link(link.context, _attributes(link.attributes)) for link in span.links],
        kind=span.kind,
        status=status,
        start_time=span.start_time,
        end_time=span.end_time,
        instrumentation_scope=span.instrumentation_scope,
    )


class WithoutQueries(SpanExporter):
    """Hands each span to *exporter* without the queries of addresses."""

    def __init__(self, exporter: SpanExporter) -> None:
        self._exporter = exporter

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        """Export *spans* without queries."""
        return self._exporter.export([_span(span) for span in spans])

    def shutdown(self) -> None:
        """Shut the wrapped exporter or processor down."""
        self._exporter.shutdown()

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        """Flush the wrapped exporter or processor."""
        return self._exporter.force_flush(timeout_millis)


class LogsWithoutQueries(LogRecordProcessor):
    """Hands each log line to *processor* without the queries of addresses."""

    def __init__(self, processor: LogRecordProcessor) -> None:
        self._processor = processor

    def on_emit(self, log_record: ReadWriteLogRecord) -> None:
        """Cut the queries off *log_record*, then hand it on."""
        record = log_record.log_record
        record.body = without_query(record.body)
        attributes = record.attributes
        if attributes is not None:
            for key in list(attributes):
                if key in QUERY_KEYS:
                    del attributes[key]  # type: ignore[attr-defined]
                else:
                    attributes[key] = without_query(attributes[key], key)  # type: ignore[index]
        self._processor.on_emit(log_record)

    def shutdown(self) -> None:
        """Shut the wrapped exporter or processor down."""
        self._processor.shutdown()

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        """Flush the wrapped exporter or processor."""
        return self._processor.force_flush(timeout_millis)
