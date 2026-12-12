"""Read an uploaded document in a process of its own, within limits.

The libraries that read Office files and PDFs unpack whatever a file holds. They have no limit of their
own, for size, memory or time. So a document is read in a short-lived process that has all three:

* **Unpacked size.** An Office file is a ZIP archive. Before a library opens it, every part is unpacked
  once in small pieces, only to count it. The sizes the archive states are not relied on: they must match
  the count.
* **Memory and time.** The process gets a limit for each from the operating system (Linux, as in the
  images), and the caller ends it when its time is up. A PDF has no directory of sizes, so these two are
  its limits.

The process gets no environment variables of the service, so it does not know the service's secrets.

This file is in the gateway (``faden_gateway/services/gateway``) and in the backend
(``faden_backend/services/docling``), byte for byte the same -- a test in the gateway compares them. It uses
the standard library only: the process runs it as a script, without the service's package.

OWASP ASVS 5.0 V5.2.3 (unpacked size and number of files are checked before a compressed file is opened).
"""

from __future__ import annotations

import asyncio
import importlib.util
import io
import json
import os
import subprocess
import sys
import zipfile
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from copy import copy
from dataclasses import asdict, dataclass
from functools import partial
from pathlib import Path
from typing import Any

_MB = 1024 * 1024
_PIECE = 64 * 1024

#: Office files: always a ZIP archive. Any other file that is one is checked as well.
_OFFICE = frozenset({".docx", ".pptx", ".xlsx"})

#: The signature of one record in a ZIP archive's directory.
_DIRECTORY_RECORD = b"PK\x01\x02"

#: How many documents one service process reads at a time. The others wait.
_READERS = ThreadPoolExecutor(max_workers=2, thread_name_prefix="document")

_TOO_LARGE = "This file is too large to read:"
_TOO_MUCH = "This file takes too much memory or time to read."
_PACKED = "This file is packed in a way that cannot be read."
_BUSY = "The server is busy reading other files. Try again in a few minutes."


@dataclass(frozen=True)
class Limits:
    """What reading one document may take."""

    #: All parts of an archive together, unpacked.
    unpacked_mb: int
    #: One part of an archive, unpacked.
    part_mb: int
    #: How long reading may take.
    seconds: int
    #: How long the document waits for its turn. ``None``: until it comes.
    wait_seconds: int | None = None
    #: Parts of an archive.
    parts: int = 10_000
    #: The text that comes out, as UTF-8. The service takes it into its own memory.
    text_mb: int = 32
    #: Address space of the process, with Python and the libraries.
    memory_mb: int = 1024


class DocumentRefusedError(Exception):
    """The document goes past a limit. The message is for the person who uploaded it."""


class DocumentBusyError(DocumentRefusedError):
    """Too many documents were before this one. Nothing is wrong with it."""


class DocumentUnreadableError(Exception):
    """The library could not read the document: a broken file, or not the type its name says."""


# ── In the service ────────────────────────────────────────────────────


async def read_document(
    reader: Path, data: bytes, filename: str, limits: Limits, **options: Any,
) -> dict[str, Any]:
    """What ``extract_text(data, filename, **options)`` of the file *reader* gives, as a dict.

    Raises ``DocumentRefusedError`` past a limit and ``DocumentUnreadableError`` when the library fails.
    """
    return await _in_turn(partial(_in_a_process, str(reader), data, filename, limits, options), limits)


async def check_document(data: bytes, filename: str, limits: Limits) -> None:
    """Only the check of an archive's sizes, for a file that another service reads."""
    await _in_turn(partial(_in_a_process, None, data, filename, limits, {}), limits)


async def _in_turn(call: Callable[[], dict[str, Any]], limits: Limits) -> dict[str, Any]:
    job = _READERS.submit(call)
    answer = asyncio.wrap_future(job)
    try:
        await asyncio.wait({answer}, timeout=limits.wait_seconds)
        # A job can be cancelled until its turn comes. From then on, the time for reading counts.
        if not answer.done() and job.cancel():
            raise DocumentBusyError(_BUSY)
        return await answer
    finally:
        job.cancel()  # still waiting when the request ended: it gives up its place


def _in_a_process(
    reader: str | None, data: bytes, filename: str, limits: Limits, options: dict[str, Any],
) -> dict[str, Any]:
    # On standard input, not as arguments: those can be read in the list of processes. The file's name stays
    # here, only its suffix is told.
    suffix = Path(filename).suffix.lower()
    order = {"reader": reader, "suffix": suffix, "limits": asdict(limits), "options": options}
    try:
        done = subprocess.run(  # noqa: S603 - this file, by the running interpreter
            [sys.executable, "-I", __file__],
            input=json.dumps(order).encode() + b"\n" + data,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=limits.seconds,
            env=_environment(),
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise DocumentRefusedError(_TOO_MUCH) from exc
    # Ended by the system, for its time or its memory: no answer, or the beginning of one.
    answer: dict[str, Any] = {"refused": _TOO_MUCH}
    end = done.stdout.find(b"\n")
    if done.returncode == 0 and end >= 0:
        answer = json.loads(done.stdout[:end])
    if "refused" in answer:
        raise DocumentRefusedError(answer["refused"])
    if "unreadable" in answer:
        raise DocumentUnreadableError(answer["unreadable"])
    # Decoded in place: the text can be large, and a copy of it would be as well.
    return {**answer["result"], "content": str(memoryview(done.stdout)[end + 1 :], "utf-8")}


def _environment() -> dict[str, str]:
    """What an interpreter needs to start, and one thread per numeric library: each reserves memory."""
    needed = ("PATH", "LD_LIBRARY_PATH", "SYSTEMROOT")
    kept = {name: os.environ[name] for name in needed if name in os.environ}
    return {**kept, "LANG": "C.UTF-8", "OMP_NUM_THREADS": "1", "OPENBLAS_NUM_THREADS": "1"}


# ── In the process ────────────────────────────────────────────────────


def _main() -> None:
    # The answer goes to the real standard output. Anything a library prints does not.
    answers = os.fdopen(os.dup(sys.stdout.fileno()), "wb")
    os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
    order = json.loads(sys.stdin.buffer.readline())
    limits = Limits(**order["limits"])
    _limit_this_process(limits)
    text = b""
    answer: dict[str, Any]
    try:
        data = sys.stdin.buffer.read()
        result = _read(order["reader"], data, order["suffix"], limits, order["options"])
        # Half of a character (a lone surrogate) becomes "?": the database does not take it.
        text = result.pop("content", "").encode("utf-8", "replace")
        if len(text) > limits.text_mb * _MB:
            raise DocumentRefusedError(f"{_TOO_LARGE} it holds more than {limits.text_mb} MB of text.")
        answer = {"result": result}
    except DocumentRefusedError as exc:
        answer, text = {"refused": str(exc)}, b""
    except Exception as exc:  # whatever a library raises for a file it cannot read
        answer = {"unreadable": f"{type(exc).__name__}: {str(exc)[:300]}"}
        if _out_of_memory(exc):
            answer = {"refused": _TOO_MUCH}
    # One line of JSON, then the text as it is.
    answers.write(json.dumps(answer).encode() + b"\n")
    answers.write(text)
    answers.close()


def _out_of_memory(exc: BaseException | None) -> bool:
    """Whether *exc* is, or comes from, memory that was not given. A library may raise its own for it."""
    while exc is not None and not isinstance(exc, MemoryError):
        exc = exc.__cause__ or exc.__context__
    return exc is not None


def _limit_this_process(limits: Limits) -> None:
    if sys.platform != "linux":  # a developer's machine: only the caller's time limit holds there
        return
    import resource  # noqa: PLC0415 - not on Windows

    for kind, most in (
        (resource.RLIMIT_AS, limits.memory_mb * _MB),
        (resource.RLIMIT_CPU, limits.seconds),  # ends it even when the service is gone
        (resource.RLIMIT_CORE, 0),
    ):
        held = resource.getrlimit(kind)[1]
        limit = most if held == resource.RLIM_INFINITY else min(most, held)
        resource.setrlimit(kind, (limit, limit))
    # When the machine itself runs out of memory, this process goes first and the service stays.
    Path("/proc/self/oom_score_adj").write_text("1000", encoding="ascii")


def _read(
    reader: str | None, data: bytes, suffix: str, limits: Limits, options: dict[str, Any],
) -> dict[str, Any]:
    if suffix in _OFFICE or zipfile.is_zipfile(io.BytesIO(data)):
        check_archive(data, limits)
    if reader is None:
        return {}
    spec = importlib.util.spec_from_file_location("document_reader", reader)
    if spec is None or spec.loader is None:  # not for a .py file
        raise ImportError(reader)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses look their module up there
    spec.loader.exec_module(module)
    result: dict[str, Any] = module.extract_text(data, f"document{suffix}", **options).to_dict()
    return result


def check_archive(data: bytes, limits: Limits) -> None:
    """Unpack every part of the archive *data* in small pieces and count. Raises past a limit."""
    # Counted before the directory is read: reading it makes an object of each record.
    if data.count(_DIRECTORY_RECORD) > limits.parts:
        raise DocumentRefusedError(f"{_TOO_LARGE} it has more than {limits.parts} parts.")
    total = 0
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        for info in archive.infolist():
            # The two ways Office files are packed. For the others, Python unpacks a piece without a limit.
            if info.compress_type not in {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED}:
                raise DocumentRefusedError(_PACKED)
            # zipfile stops at the size an entry states, so this copy states one past the limit.
            entry = copy(info)
            entry.file_size = limits.part_mb * _MB + 2 * _PIECE
            size = 0
            with archive.open(entry) as part:
                while piece := part.read(_PIECE):
                    size += len(piece)
                    if size > limits.part_mb * _MB:
                        said = f"one part unpacks to more than {limits.part_mb} MB."
                        raise DocumentRefusedError(f"{_TOO_LARGE} {said}")
                    if total + size > limits.unpacked_mb * _MB:
                        said = f"it unpacks to more than {limits.unpacked_mb} MB."
                        raise DocumentRefusedError(f"{_TOO_LARGE} {said}")
            # A library may reserve memory by the stated size, or stop reading there.
            if size != info.file_size:
                raise DocumentRefusedError(_PACKED)
            total += size


if __name__ == "__main__":
    _main()
