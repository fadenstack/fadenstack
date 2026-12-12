"""A document is read in a process of its own, within limits for size, memory and time."""

from __future__ import annotations

import asyncio
import io
import struct
import sys
import textwrap
import zipfile
import zlib
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from faden_gateway.db.models.gateway import ExtractionStatus
from faden_gateway.services.gateway import attachment_service, document_process, extraction
from faden_gateway.services.gateway.attachment_service import DOCUMENT_LIMITS, AttachmentError
from faden_gateway.services.gateway.document_process import (
    DocumentRefusedError,
    DocumentUnreadableError,
    Limits,
    check_archive,
    check_document,
    read_document,
)
from tests.test_attachment_extraction import _Docling, _docx, _pdf, _pptx, _service, _upload, _xlsx

pytestmark = pytest.mark.anyio

SMALL = Limits(unpacked_mb=2, part_mb=1, seconds=60, parts=20)
EXTRACTION = Path(extraction.__file__)
_MB = 1024 * 1024

on_linux = pytest.mark.skipif(sys.platform != "linux", reason="the limits of the operating system, as in the images")


def _zip(*sizes: int, how: int = zipfile.ZIP_DEFLATED) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", how) as archive:
        for number, size in enumerate(sizes):
            archive.writestr(f"part{number}.xml", b"\0" * size)
    return out.getvalue()


def _stating(data: bytes, size: int) -> bytes:
    """*data*, an archive of one part, that states *size* for it in both places."""
    raw = bytearray(data)
    record = raw.rfind(b"PK\x01\x02")
    raw[22:26] = raw[record + 24 : record + 28] = struct.pack("<I", size)
    return bytes(raw)


def _reader(folder: Path, body: str) -> Path:
    """A reader that does *body* and returns ``said``."""
    # A name of its own each time: Python keeps compiled files by name, size and second.
    path = folder / f"reader{len(list(folder.glob('reader*.py')))}.py"
    path.write_text(textwrap.dedent("""
        import os, sys, time
        class Read:
            def __init__(self, said): self.said = said
            def to_dict(self): return {"content": self.said, "metadata": {}}
        def extract_text(data, filename, **options):
            said = ""
        """) + textwrap.indent(textwrap.dedent(body), "    ") + "\n    return Read(said)\n", encoding="utf-8")
    return path


# ── Archives ─────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("data", "said"),
    [
        (_zip(_MB + 1), "one part unpacks to more than 1 MB"),
        (_zip(_MB, _MB, 1), "it unpacks to more than 2 MB"),
        (_zip(*[1] * 21), "more than 20 parts"),
        (_stating(_zip(_MB + 1), 100), "one part unpacks to more than 1 MB"),  # more inside than it states
        (_stating(_zip(1000), 100), "packed in a way"),
        (_stating(_zip(1000), 5000), "packed in a way"),
        (_zip(1000, how=zipfile.ZIP_BZIP2), "packed in a way"),
        (_zip(1000, how=zipfile.ZIP_LZMA), "packed in a way"),
    ],
    ids=["part", "total", "parts", "states-less-large", "states-less", "states-more", "bzip2", "lzma"],
)
def test_an_archive_past_a_limit_is_refused(data: bytes, said: str) -> None:
    with pytest.raises(DocumentRefusedError, match=said):
        check_archive(data, SMALL)


def test_an_archive_at_the_limits_is_read() -> None:
    check_archive(_zip(_MB, _MB), SMALL)
    check_archive(_zip(*[1] * 20), SMALL)
    check_archive(_zip(_MB, how=zipfile.ZIP_STORED), SMALL)


def test_counting_holds_one_piece_at_a_time(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[int] = []
    read = zipfile.ZipExtFile.read

    def watched(self: zipfile.ZipExtFile, n: int | None = -1) -> bytes:
        asked.append(-1 if n is None else n)
        return read(self, n)

    monkeypatch.setattr(zipfile.ZipExtFile, "read", watched)
    with pytest.raises(DocumentRefusedError):
        check_archive(_stating(_zip(3 * _MB), 100), SMALL)
    assert set(asked) == {64 * 1024}
    assert len(asked) == 17  # it stopped right after the first MB


# ── The process ──────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("filename", "data", "expected"),
    [
        ("report.pdf", _pdf(["Lisbon closes in June"]), "Lisbon closes in June"),
        ("memo.docx", _docx("Lisbon closes in June", "Köln öffnet, 東京"), "Köln öffnet, 東京"),
        ("costs.xlsx", _xlsx(), "Lisbon | 1200"),
        ("deck.pptx", _pptx("Lisbon closes in June"), "Lisbon closes in June"),
    ],
    ids=["pdf", "docx", "xlsx", "pptx"],
)
async def test_a_document_reads_the_same_as_without_the_process(filename: str, data: bytes, expected: str) -> None:
    got = await read_document(EXTRACTION, data, filename, DOCUMENT_LIMITS, max_pages=50)
    assert expected in got["content"]
    assert got == extraction.extract_text(data, filename, max_pages=50).to_dict()


async def test_the_process_does_not_know_the_services_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FADEN_GATEWAY_ENCRYPTION_KEY", "not-for-the-process")
    reader = _reader(tmp_path, 'said = " ".join(sorted(os.environ)) + " " + " ".join(sys.argv) + " " + filename')
    said = (await read_document(reader, b"x", "Salaries 2026.txt", SMALL))["content"]
    assert "FADEN" not in said
    assert "Salaries" not in said
    assert said.endswith(" document.txt")


async def test_what_a_library_prints_is_not_the_answer(tmp_path: Path) -> None:
    reader = _reader(tmp_path, 'print("noise"); os.write(1, b"more noise"); said = "text"')
    assert (await read_document(reader, b"x", "a.txt", SMALL))["content"] == "text"


async def test_half_a_character_does_not_reach_the_service(tmp_path: Path) -> None:
    reader = _reader(tmp_path, r'said = "a\ud800b"')
    assert (await read_document(reader, b"x", "a.txt", SMALL))["content"] == "a?b"


async def test_a_reader_that_takes_too_long_is_ended(tmp_path: Path) -> None:
    reader = _reader(tmp_path, "time.sleep(60)")
    with pytest.raises(DocumentRefusedError, match="too much memory or time"):
        await read_document(reader, b"x", "a.txt", replace(SMALL, seconds=2))


async def test_a_process_that_dies_is_a_refusal(tmp_path: Path) -> None:
    reader = _reader(tmp_path, "os._exit(139)")
    with pytest.raises(DocumentRefusedError, match="too much memory or time"):
        await read_document(reader, b"x", "a.txt", SMALL)


@pytest.mark.parametrize("how", [
    "raise MemoryError",
    """
    try:
        raise MemoryError
    except MemoryError as exc:
        raise ValueError("the library's own error")
    """,
], ids=["plain", "wrapped"])
async def test_a_reader_out_of_memory_is_a_refusal(how: str, tmp_path: Path) -> None:
    reader = _reader(tmp_path, how)
    with pytest.raises(DocumentRefusedError, match="too much memory or time"):
        await read_document(reader, b"x", "a.txt", SMALL)


async def test_too_much_text_is_a_refusal(tmp_path: Path) -> None:
    reader = _reader(tmp_path, 'said = "\u6771" * 349_526')  # three bytes each
    with pytest.raises(DocumentRefusedError, match="more than 1 MB of text"):
        await read_document(reader, b"x", "a.txt", replace(SMALL, text_mb=1))
    reader = _reader(tmp_path, 'said = "\u6771" * 349_525')
    assert len((await read_document(reader, b"x", "a.txt", replace(SMALL, text_mb=1)))["content"]) == 349_525


async def test_the_text_keeps_its_lines(tmp_path: Path) -> None:
    reader = _reader(tmp_path, r'said = "\n\nfirst\r\nsecond\x00\n"')
    assert (await read_document(reader, b"x", "a.txt", SMALL))["content"] == "\n\nfirst\r\nsecond\x00\n"


async def test_a_broken_file_is_unreadable_not_refused() -> None:
    with pytest.raises(DocumentUnreadableError, match="BadZipFile"):
        await read_document(EXTRACTION, b"not a zip archive", "memo.docx", SMALL)


async def test_an_archive_is_checked_whatever_it_is_called() -> None:
    large = _zip(_MB + 1)
    for name in ("memo.docx", "book.odt", "no-suffix"):
        with pytest.raises(DocumentRefusedError, match="one part"):
            await check_document(large, name, SMALL)
    await check_document(_pdf(["text"]), "report.pdf", SMALL)


@on_linux
async def test_the_process_has_the_limits(tmp_path: Path) -> None:
    reader = _reader(tmp_path, """
        import resource
        said = " ".join(str(resource.getrlimit(kind)[0]) for kind in (
            resource.RLIMIT_AS, resource.RLIMIT_CPU, resource.RLIMIT_CORE))
        said += " " + open("/proc/self/oom_score_adj").read().strip()
        """)
    said = (await read_document(reader, b"x", "a.txt", SMALL))["content"]
    assert said == f"{1024 * _MB} 60 0 1000"


@on_linux
async def test_memory_past_the_limit_is_not_given(tmp_path: Path) -> None:
    reader = _reader(tmp_path, "said = str(len(bytearray(600 * 1024 * 1024)))")
    with pytest.raises(DocumentRefusedError, match="too much memory or time"):
        await read_document(reader, b"x", "a.txt", replace(SMALL, memory_mb=512))


@on_linux
async def test_a_pdf_stays_within_the_memory() -> None:
    """A PDF has no directory of sizes, so the memory limit is the one that counts."""
    pack = zlib.compressobj(9)
    stream = b"".join(pack.compress(b"\n" * _MB) for _ in range(600)) + pack.flush()
    page = b"BT /F1 12 Tf 72 720 Td (here) Tj ET"
    plain = b"<< /Length %d >>\nstream\n%s" % (len(page), page)
    data = _pdf(["here"])
    assert plain in data
    data = data.replace(plain, b"<< /Length %d /Filter /FlateDecode >>\nstream\n%s" % (len(stream), stream))
    with pytest.raises(DocumentRefusedError, match="too much memory or time"):
        await read_document(EXTRACTION, data, "report.pdf", replace(SMALL, memory_mb=512), max_pages=50)


# ── An attachment ────────────────────────────────────────────────────


@pytest.mark.parametrize("docling", [None, _Docling(), _Docling(fail=True)], ids=["local", "docling", "docling-down"])
async def test_a_refused_attachment_is_not_kept(docling: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(attachment_service, "DOCUMENT_LIMITS", SMALL)
    service, dao, store = _service(docling)
    with pytest.raises(AttachmentError, match="too large to read: one part unpacks to more than 1 MB") as refused:
        await _upload(service, _zip(_MB + 1), "memo.docx")
    assert refused.value.status_code == 413
    assert store.keys == []
    assert dao.created == []
    assert docling is None or docling.calls == 0


async def test_a_document_waits_for_its_turn_only_so_long(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Two are read at a time. The next ones wait, and are told when that takes too long."""
    started = tmp_path / "started"
    started.mkdir()
    slow = _reader(tmp_path, f"""
        open(os.path.join({str(started)!r}, str(os.getpid())), "w").close()
        time.sleep(3)
        said = "read"
        """)
    reading = [asyncio.create_task(read_document(slow, b"x", "a.txt", SMALL)) for _ in range(2)]
    while len(list(started.iterdir())) < 2:
        await asyncio.sleep(0.01)
    monkeypatch.setattr(attachment_service, "DOCUMENT_LIMITS", replace(SMALL, wait_seconds=1))
    service, dao, store = _service()
    with pytest.raises(AttachmentError, match="busy reading other files") as busy:
        await _upload(service, _docx("Lisbon closes in June"), "memo.docx")
    assert busy.value.status_code == 503
    assert store.keys == dao.created == []
    assert [r["content"] for r in await asyncio.gather(*reading)] == ["read", "read"]
    await _upload(service, _docx("Lisbon closes in June"), "memo.docx")  # its turn comes now
    assert len(store.keys) == 1


async def test_a_document_nobody_waits_for_gives_up_its_place(tmp_path: Path) -> None:
    slow = _reader(tmp_path, 'time.sleep(1)\nsaid = "read"')
    reading = [asyncio.create_task(read_document(slow, b"x", "a.txt", SMALL)) for _ in range(2)]
    left = _reader(tmp_path, f'open({str(tmp_path / "read")!r}, "w").close()\nsaid = ""')
    waiting = asyncio.create_task(read_document(left, b"x", "a.txt", SMALL))
    await asyncio.sleep(0.1)
    waiting.cancel()
    await asyncio.gather(*reading)
    assert (await read_document(slow, b"x", "a.txt", SMALL))["content"] == "read"
    assert waiting.cancelled()
    assert not (tmp_path / "read").exists()


async def test_docling_is_not_given_a_broken_office_file() -> None:
    docling = _Docling()
    service, _, _ = _service(docling)
    attachment = await _upload(service, b"not a zip archive", "memo.docx")
    assert attachment["extraction_status"] == ExtractionStatus.FAILED
    assert docling.calls == 0


def test_the_backend_carries_the_same_module() -> None:
    """Chat attachments and the knowledge base read a document with the same code."""
    backend = Path(__file__).resolve().parents[2] / "backend/faden_backend/services/docling/document_process.py"
    if not backend.exists():
        pytest.skip("not a checkout of the whole repository")
    assert backend.read_bytes() == Path(document_process.__file__).read_bytes()
