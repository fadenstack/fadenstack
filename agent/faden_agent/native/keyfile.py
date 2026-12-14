"""Pass the native worker its watermark key through a private file."""

from __future__ import annotations

import errno
import logging
import os
from pathlib import Path

from faden_agent.native.common import NativeError
from faden_agent.native.folders import DIRECTORY_FLAGS, remove_entry, restore_dir_access

log = logging.getLogger(__name__)


def _open_key_dir(path: Path, *, repair: bool = False) -> int:
    temp = os.open(path.parent.parent, DIRECTORY_FLAGS)
    try:
        if repair:
            restore_dir_access(path.parent.name, temp)
        return os.open(path.parent.name, DIRECTORY_FLAGS, dir_fd=temp)
    finally:
        os.close(temp)


def _unlink_key(path: Path, directory: int) -> None:
    try:
        os.unlink(path.name, dir_fd=directory)
    except FileNotFoundError:
        pass


def write_key(path: Path, key: int) -> None:
    os.mkdir(path.parent, 0o700)  # the worker's temporary folder is fresh at every start
    directory = _open_key_dir(path)
    try:
        _unlink_key(path, directory)
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW | os.O_CLOEXEC
        fd = os.open(path.name, flags, 0o600, dir_fd=directory)
        with os.fdopen(fd, "w", encoding="ascii") as handle:
            os.fchmod(handle.fileno(), 0o600)
            handle.write(f"{key}\n")
            handle.flush()
            os.fsync(handle.fileno())
    finally:
        os.close(directory)


def _remove_key(path: Path) -> None:
    try:
        directory = _open_key_dir(path, repair=True)
    except OSError as exc:
        if exc.errno in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
            return
        raise
    try:
        remove_entry(path, directory)
    finally:
        os.close(directory)


def remove_key(path: Path) -> None:
    try:
        _remove_key(path)
    except NativeError as exc:
        log.warning("%s", exc)
    except OSError as exc:
        log.warning("Could not remove native watermark entry %s: %s", path, exc.strerror)
