"""Letting go of the page cache that model files hold, on machines whose accelerator shares system memory.

Where the accelerator has no memory of its own (unified memory, as on a DGX Spark or a Grace Hopper machine), the
pages the kernel keeps of files read earlier, the page cache, count as used when an engine asks the driver how much
memory is free. vLLM checks that figure when it starts and refuses to start when less is free than the model's share
asks for. Model files fill that cache: a download, the checksum read after it, and each load read every byte. On a
128 GiB DGX Spark with 41 GiB of cached files the driver reported 5 GiB free, and no model could start; after
``posix_fadvise(POSIX_FADV_DONTNEED)`` over the model files it reported 35 GiB (measured 23 Dec 2026).

The advice needs no root: it only tells the kernel that this process will not read the file again, and the kernel
drops the file's clean pages. Nothing on disk changes. The agent gives it

- over its model store and the machine's Hugging Face cache, before it starts a model or changes a model's copy
  count, which also covers what an earlier load left;
- over one model's folder, after it has synced that model's files.

A machine with its own accelerator memory is left alone: there the cache costs the accelerator nothing, and it makes
the next load faster. Only Linux has the call. A release never fails the command around it.
"""

from __future__ import annotations

import asyncio
import logging
import os
import stat
import sys
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

#: The longest one release walks. A store with very many files stays partly cached rather than holding up a start.
TIME_LIMIT_SEC = 20.0


@dataclass(slots=True)
class Released:
    """What one release covered."""

    files: int = 0
    bytes: int = 0
    skipped: int = 0
    errors: int = 0
    seconds: float = 0.0
    truncated: bool = False


def supported() -> bool:
    """Whether this system can advise the kernel to drop a file's pages (Linux)."""
    return sys.platform.startswith("linux") and hasattr(os, "posix_fadvise")


def _fadvise(fd: int) -> None:
    os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)  # type: ignore[attr-defined]


def _open_flags() -> int:
    # O_NOFOLLOW: a file swapped for a link after the walk saw it is not opened. O_NONBLOCK: a FIFO cannot hold the
    # open up (it is skipped after fstat anyway).
    flags = os.O_RDONLY
    for name in ("O_NOFOLLOW", "O_NONBLOCK", "O_CLOEXEC"):
        flags |= getattr(os, name, 0)
    return flags


def release(
    roots: Iterable[str | os.PathLike[str]],
    *,
    time_limit_sec: float = TIME_LIMIT_SEC,
    clock: Callable[[], float] = time.monotonic,
) -> Released:
    """Advise the kernel to drop the cached pages of every regular file under *roots*.

    Links are not followed: a Hugging Face snapshot links into its ``blobs`` folder, which the walk reaches by itself,
    and a link out of the roots is never opened. A file reached twice through hard links counts once.
    """
    out = Released()
    if not supported():
        return out
    start = clock()
    flags = _open_flags()
    seen: set[tuple[int, int]] = set()
    for root in roots:
        top = Path(root)
        if not top.is_dir():
            continue
        for dirpath, _dirnames, filenames in os.walk(top, followlinks=False):
            for name in filenames:
                if clock() - start > time_limit_sec:
                    out.truncated = True
                    out.seconds = clock() - start
                    return out
                path = os.path.join(dirpath, name)
                try:
                    st = os.lstat(path)
                except OSError:
                    out.errors += 1
                    continue
                if not stat.S_ISREG(st.st_mode):
                    out.skipped += 1
                    continue
                key = (st.st_dev, st.st_ino)
                if key in seen:
                    continue
                seen.add(key)
                try:
                    fd = os.open(path, flags)
                except OSError:
                    out.errors += 1
                    continue
                try:
                    if not stat.S_ISREG(os.fstat(fd).st_mode):
                        out.skipped += 1
                        continue
                    _fadvise(fd)
                except OSError:
                    out.errors += 1
                    continue
                finally:
                    os.close(fd)
                out.files += 1
                out.bytes += st.st_size
    out.seconds = clock() - start
    return out


def _leaf(name: Any) -> str | None:
    """*name* if it is one folder name inside the store (``models--org--name``), else None."""
    if not isinstance(name, str):
        return None
    name = name.strip()
    if not name or name in {".", ".."} or "/" in name or "\\" in name or "\x00" in name:
        return None
    return name


class PageCacheRelease:
    """Releases model files' page cache before a model starts, where the accelerator shares system memory.

    *gpu_collector* is the agent's collector (``faden_agent.gpu``): its snapshot says whether the memory is unified.
    The answer is asked when a release is first due, not when the agent starts, because the driver may not be ready
    then. A machine with no accelerator seen yet is asked again next time.
    """

    def __init__(
        self,
        *,
        store_root: str | os.PathLike[str] | None,
        other_roots: Iterable[str | os.PathLike[str] | None] = (),
        gpu_collector: Any = None,
    ) -> None:
        self._store = Path(store_root) if store_root else None
        roots = [self._store] if self._store else []
        roots += [Path(r) for r in other_roots if r]
        self._roots = tuple(roots)
        self._collector = gpu_collector
        self._unified: bool | None = None
        self._lock = asyncio.Lock()

    async def _enabled(self) -> bool:
        if not self._roots or not supported() or self._collector is None:
            return False
        if self._unified is None:
            try:
                snapshot = await self._collector.snapshot()
            except Exception:  # noqa: BLE001 - unknown hardware is treated as not unified
                log.debug("GPU snapshot failed; page cache left alone", exc_info=True)
                return False
            if not getattr(snapshot, "count", 0):
                return False
            self._unified = bool(getattr(snapshot, "unified_memory", False))
        return self._unified

    async def before_start(self, what: str) -> Released | None:
        """Release the store's and the Hugging Face cache's pages before *what* (a model start)."""
        if not await self._enabled():
            return None
        return await self._run(self._roots, f"before {what}")

    async def after_sync(self, model_dir_name: Any) -> Released | None:
        """Release the pages of the model folder *model_dir_name* in the store, after its files were synced."""
        name = _leaf(model_dir_name)
        if name is None or self._store is None or not await self._enabled():
            return None
        return await self._run((self._store / name,), f"after syncing {name}")

    async def _run(self, roots: tuple[Path, ...], when: str) -> Released | None:
        async with self._lock:
            try:
                result = await asyncio.to_thread(release, roots)
            except Exception:  # noqa: BLE001 - a release never fails the command around it
                log.warning("Page cache release %s failed", when, exc_info=True)
                return None
        log.info(
            "Page cache: released %d model files (%.1f GiB) %s in %.2f s%s%s",
            result.files,
            result.bytes / 2**30,
            when,
            result.seconds,
            f", {result.errors} could not be opened" if result.errors else "",
            ", stopped at the time limit" if result.truncated else "",
        )
        return result
