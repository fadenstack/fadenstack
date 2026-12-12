"""A document of the knowledge base is read within limits, and a job that never finishes is given up."""

from __future__ import annotations

import io
import zipfile
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest
from docx import Document
from pdfplumber.page import Page
from sqlalchemy.ext.asyncio import AsyncSession

from faden_backend.db.dao.rag_lite_dao import RagLiteChunkDAO, RagLiteDocumentDAO, RagLiteIngestJobDAO
from faden_backend.db.models.rag_lite import (
    MAX_EMBEDDING_DIM,
    RagLiteDocumentStatus,
    RagLiteIngestJob,
    RagLiteJobStatus,
)
from faden_backend.services.docling import fallback
from faden_backend.services.docling import processor as processing
from faden_backend.services.docling.document_process import DocumentRefusedError, Limits
from faden_backend.services.rag_lite.service import MAX_STARTS, RagLiteService
from faden_backend.settings import settings

SMALL = Limits(unpacked_mb=2, part_mb=1, seconds=60)


def _docx(text: str) -> bytes:
    doc = Document()
    doc.add_paragraph(text)
    out = io.BytesIO()
    doc.save(out)
    return out.getvalue()


def _large() -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("word/document.xml", b" " * (1024 * 1024 + 1))
    return out.getvalue()


@pytest.fixture(params=[False, True], ids=["fallback", "docling"])
def docling(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    """With and without the Docling service. Gives the names of the files it was sent."""
    sent: list[str] = []

    async def convert(self: Any, file_bytes: bytes, filename: str, **kwargs: Any) -> dict[str, Any]:
        sent.append(filename)
        return {"content": "from docling", "metadata": {}, "chunks": []}

    monkeypatch.setattr(settings, "docling_enabled", request.param)
    monkeypatch.setattr(processing.DocumentProcessor, "_via_docling", convert)
    monkeypatch.setattr(processing, "DOCUMENT_LIMITS", SMALL)
    yield sent


async def test_a_document_past_a_limit_is_refused(docling: list[str]) -> None:
    with pytest.raises(DocumentRefusedError, match="one part unpacks to more than 1 MB"):
        await processing.DocumentProcessor().process(_large(), "plan.docx")
    assert docling == []


async def test_a_broken_document_is_read_as_nothing(docling: list[str]) -> None:
    """As before: the document is there and holds no text."""
    result = await processing.DocumentProcessor().process(b"not a zip archive", "plan.docx")
    assert result["content"] == ""
    assert result["metadata"]["format_detected"] == "docx"
    assert docling == []


async def test_documents_are_read_without_docling(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "docling_enabled", False)
    process = processing.DocumentProcessor().process
    for name, data, expected, kind in (
        ("plan.docx", _docx("Lisbon closes in June"), "Lisbon closes in June", "docx"),
        ("notes.MD", "# Köln öffnet".encode(), "# Köln öffnet", "md"),
        ("page.html", b"<p>Lisbon <b>closes</b></p>", "Lisbon closes", "html"),
        ("rows.csv", b"a,b\n1,2\n", "a | b\n1 | 2", "csv"),
        ("no-suffix", b"as it is", "as it is", ""),
    ):
        result = await process(data, name)
        assert result["content"] == expected, name
        assert result["metadata"]["format_detected"] == kind
        assert result["metadata"]["backend"] == "fallback"
        assert result["chunks"] == []


def _pdf(*pages: str) -> bytes:
    """A small PDF: a font and the drawing of each page."""
    parts = [b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    for page in pages:
        drawing = page.encode()
        parts.append(b"<< /Length %d >>\nstream\n%s\nendstream" % (len(drawing), drawing))
        parts.append(
            b"<< /Type /Page /Parent 99 0 R /MediaBox [0 0 600 800] "
            b"/Resources << /Font << /F1 1 0 R >> >> /Contents %d 0 R >>" % len(parts),
        )
    kids = b" ".join(b"%d 0 R" % (2 * n + 3) for n in range(len(pages)))
    out = b"%PDF-1.4\n" + b"".join(b"%d 0 obj\n%s\nendobj\n" % entry for entry in enumerate(parts, 1))
    out += b"98 0 obj\n<< /Type /Catalog /Pages 99 0 R >>\nendobj\n"
    out += b"99 0 obj\n<< /Type /Pages /Kids [%s] /Count %d >>\nendobj\n" % (kids, len(pages))
    return out + b"trailer\n<< /Root 98 0 R >>\n%%EOF\n"


def _words(text: str, x: int, y: int) -> str:
    return f"BT /F1 12 Tf {x} {y} Td ({text}) Tj ET\n"


def _table(y: int, *cells: str) -> str:
    """One row of cells, each in its box."""
    boxes = "".join(f"{100 + 90 * n} {y} 90 30 re S\n" for n in range(len(cells)))
    return boxes + "".join(_words(cell, 110 + 90 * n, y + 10) for n, cell in enumerate(cells))


def test_a_pdf_gives_its_text_and_each_table_once(monkeypatch: pytest.MonkeyPatch) -> None:
    held: list[int] = []
    pages: list[Page] = []
    find = Page.find_tables

    def find_tables(self: Page, *args: Any) -> Any:
        pages.append(self)
        tables = find(self, *args)
        held.append(sum(hasattr(page, "_layout") for page in pages))
        return tables

    monkeypatch.setattr(Page, "find_tables", find_tables)
    first = _words("Prices", 100, 700) + _table(600, "Desk", "120") + _table(400, "Lamp", "35")
    result = fallback.extract_text(_pdf(first, _words("The end", 100, 700)), "prices.pdf")
    assert result.content == "Prices\n\nDesk | 120\n\nLamp | 35\n\nThe end"
    assert (result.metadata["page_count"], result.metadata["tables_found"]) == (2, 2)
    assert held == [1, 1]  # a page is let go once it is read


# ── The ingest job ───────────────────────────────────────────────────


class _Files:
    def __init__(self, data: bytes) -> None:
        self.data = data

    async def put_bytes(self, key: str, data: bytes) -> None:
        self.data = data

    async def get_bytes(self, key: str) -> bytes:
        return self.data


class _Embedder:
    dim = MAX_EMBEDDING_DIM

    async def embed_texts(self, texts: list[str]) -> list[list[float]]:
        return [[0.1] * self.dim for _ in texts]


@pytest.fixture
async def ingest(dbsession: AsyncSession) -> Any:
    """A document with its job, and what runs the job as the worker does."""
    documents, jobs, chunks = RagLiteDocumentDAO(dbsession), RagLiteIngestJobDAO(dbsession), RagLiteChunkDAO(dbsession)

    async def submit(data: bytes, filename: str) -> SimpleNamespace:
        service = RagLiteService(_Files(data))  # type: ignore[arg-type]
        doc, job = await service.submit_file(data, filename, None, document_dao=documents, job_dao=jobs)
        await dbsession.flush()

        async def run(processor: Any | None = None) -> RagLiteIngestJob:
            await service.process_document(
                doc.id, job.id, document_dao=documents, chunk_dao=chunks, job_dao=jobs,
                embedding_client=_Embedder(), processor=processor,  # type: ignore[arg-type]
            )
            await dbsession.flush()
            await dbsession.refresh(job, ["events"])
            return job

        return SimpleNamespace(doc=doc, job=job, run=run)

    return submit


async def test_a_refused_document_ends_its_job_with_the_reason(ingest: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(processing, "DOCUMENT_LIMITS", SMALL)
    it = await ingest(_large(), "plan.docx")
    job = await it.run()
    assert job.status == RagLiteJobStatus.FAILED
    assert job.error_message == "This file is too large to read: one part unpacks to more than 1 MB."
    assert it.doc.status == RagLiteDocumentStatus.ERROR  # so it can be retried


class _Stopped(BaseException):
    """The worker goes away in the middle of the job."""


async def test_a_job_that_never_finishes_is_given_up(ingest: Any) -> None:
    """The message of a job whose worker stopped comes back. Each start counts, also when nothing after it was saved."""
    calls = 0

    class _Processor:
        async def process(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
            nonlocal calls
            calls += 1
            raise _Stopped

    it = await ingest(b"text", "plan.txt")
    for _ in range(MAX_STARTS):
        with pytest.raises(_Stopped):
            await it.run(_Processor())
    job = await it.run(_Processor())
    assert calls == MAX_STARTS
    assert job.status == RagLiteJobStatus.FAILED
    assert job.error_message == "Started 3 times and never finished. It is not started again by itself."
    assert it.doc.status == RagLiteDocumentStatus.ERROR


async def test_a_job_that_comes_back_once_still_finishes(ingest: Any) -> None:
    class _Processor:
        async def process(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
            raise _Stopped

    it = await ingest(b"The plant room key is at the site office.", "plan.txt")
    with pytest.raises(_Stopped):
        await it.run(_Processor())
    job = await it.run()
    assert job.status == RagLiteJobStatus.COMPLETED
    assert it.doc.status == RagLiteDocumentStatus.READY
