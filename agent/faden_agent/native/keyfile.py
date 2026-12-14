"""Pass the native worker its watermark key through a private file."""

from __future__ import annotations

import errno
import logging
import os
import shutil
import stat
from pathlib import Path

from faden_agent.native.common import NativeError, ensure_private_dir

log = logging.getLogger(__name__)
_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


def _restore_dir_access(name: str, directory: int) -> None:
    mode = os.stat(name, dir_fd=directory, follow_symlinks=False).st_mode
    if stat.S_ISDIR(mode) and mode & 0o700 != 0o700:
        os.chmod(name, 0o700, dir_fd=directory, follow_symlinks=False)


def _open_key_dir(path: Path, *, repair: bool = False) -> int:
    temp = os.open(path.parent.parent, _DIRECTORY_FLAGS)
    try:
        if repair:
            _restore_dir_access(path.parent.name, temp)
        return os.open(path.parent.name, _DIRECTORY_FLAGS, dir_fd=temp)
    finally:
        os.close(temp)


def _unlink_key(path: Path, directory: int) -> None:
    try:
        os.unlink(path.name, dir_fd=directory)
    except FileNotFoundError:
        pass


def _remove_entry(name: str, directory: int) -> None:
    try:
        mode = os.stat(name, dir_fd=directory, follow_symlinks=False).st_mode
        if stat.S_ISDIR(mode):
            shutil.rmtree(name, dir_fd=directory)
        else:
            os.unlink(name, dir_fd=directory)
    except FileNotFoundError:
        pass


def write_key(path: Path, key: int) -> None:
    if path.parent.parent.is_symlink() or path.parent.is_symlink():
        raise NativeError("watermark key directory must not be a symlink")
    ensure_private_dir(path.parent)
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
        _remove_entry(path.name, directory)
    finally:
        os.close(directory)


def remove_key(path: Path) -> None:
    try:
        _remove_key(path)
    except (OSError, RecursionError) as exc:
        log.warning("Could not remove native watermark entry %s: %s", path, exc)
