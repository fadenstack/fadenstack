"""Unified document processing facade.

Abstracts over two backends:

1. **Docling service** — high-quality, layout-aware conversion with OCR
   and table extraction.  Requires the ``docling`` Docker profile to be
   active and ``docling_enabled=True``.

2. **Fallback extractor** — lightweight, dependency-light text
   extraction using pdfplumber / python-docx / etc.  No OCR, limited table
   structure, no heading hierarchy.  Always available.

Usage::

    from faden_backend.services.docling.processor import DocumentProcessor

    processor = DocumentProcessor()
    result = await processor.process(
        file_bytes=raw,
        filename="report.pdf",
        chunk=True,
    )
    print(result["content"])
"""

from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Any

from faden_backend.services.docling import fallback
from faden_backend.services.docling.document_process import (
    DocumentUnreadableError,
    Limits,
    check_document,
    read_document,
)
from faden_backend.settings import settings

logger = logging.getLogger(__name__)

#: What reading one document of the knowledge base may take: its size unpacked, and the time. Below the
#: 30 minutes after which RabbitMQ takes a message back from a worker that has not finished with it.
DOCUMENT_LIMITS = Limits(unpacked_mb=400, part_mb=300, seconds=900)


class DocumentProcessor:
    """Route document conversion to Docling or the local fallback."""

    async def process(
        self,
        file_bytes: bytes,
        filename: str,
        *,
        format: str = "markdown",  # noqa: A002
        ocr: bool = True,
        table_mode: str = "fast",
        chunk: bool = False,
        chunk_max_tokens: int = 512,
        chunk_overlap: int = 64,
        max_pages: int | None = None,
    ) -> dict[str, Any]:
        """Process a document, choosing the best available backend.

        Returns a dict with ``content``, ``metadata``, and ``chunks``
        keys — identical shape regardless of which backend was used.

        Raises ``DocumentRefusedError`` for a document that goes past the
        limits for reading one, whichever backend would read it.
        """
        if settings.docling_enabled:
            try:
                await check_document(file_bytes, filename, DOCUMENT_LIMITS)
            except DocumentUnreadableError as exc:
                return _nothing_read(filename, exc)
            try:
                return await self._via_docling(
                    file_bytes,
                    filename,
                    format=format,
                    ocr=ocr,
                    table_mode=table_mode,
                    chunk=chunk,
                    chunk_max_tokens=chunk_max_tokens,
                    chunk_overlap=chunk_overlap,
                    max_pages=max_pages,
                )
            except Exception:
                logger.warning(
                    "Docling service call failed — falling back to local extraction",
                    exc_info=True,
                )

        return await self._via_fallback(file_bytes, filename)

    # ── Docling path ──────────────────────────────────────────────

    async def _via_docling(
        self,
        file_bytes: bytes,
        filename: str,
        **kwargs: Any,
    ) -> dict[str, Any]:
        from faden_backend.services.docling.client import DoclingClient  # noqa: PLC0415

        async with DoclingClient() as client:
            result = await client.convert(file_bytes, filename, **kwargs)
            result["metadata"]["backend"] = "docling"
            return result

    # ── Fallback path ─────────────────────────────────────────────

    async def _via_fallback(
        self,
        file_bytes: bytes,
        filename: str,
    ) -> dict[str, Any]:
        t0 = time.perf_counter()
        try:
            data = await read_document(Path(fallback.__file__), file_bytes, filename, DOCUMENT_LIMITS)
        except DocumentUnreadableError as exc:
            data = _nothing_read(filename, exc)
        elapsed_ms = int((time.perf_counter() - t0) * 1000)
        data["metadata"]["processing_time_ms"] = elapsed_ms
        data["metadata"]["backend"] = "fallback"
        return data

    # ── Health / info ─────────────────────────────────────────────

    async def backend_info(self) -> dict[str, Any]:
        """Return info about which backend is active."""
        info: dict[str, Any] = {
            "docling_enabled": settings.docling_enabled,
            "active_backend": "docling" if settings.docling_enabled else "fallback",
        }
        if settings.docling_enabled:
            from faden_backend.services.docling.client import DoclingClient  # noqa: PLC0415

            async with DoclingClient() as client:
                info["docling_healthy"] = await client.healthy()
        return info


def _nothing_read(filename: str, exc: DocumentUnreadableError) -> dict[str, Any]:
    """The empty result for a file that the library cannot read."""
    logger.error("Fallback extraction failed for %s: %s", filename, exc)
    suffix = Path(filename).suffix.lower().lstrip(".")
    return fallback.FallbackResult("", format_detected=suffix or "unknown").to_dict()
