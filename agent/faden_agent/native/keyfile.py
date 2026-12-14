"""Pass the native worker its watermark key through a private file."""

from __future__ import annotations

import os
from pathlib import Path

from faden_agent.native.common import NativeError, ensure_private_dir


def write_key(path: Path, key: int) -> None:
    if path.parent.is_symlink():
        raise NativeError("watermark key directory must not be a symlink")
    ensure_private_dir(path.parent)
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        try:
            os.unlink(path.name, dir_fd=directory)
        except FileNotFoundError:
            pass
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW | os.O_CLOEXEC
        fd = os.open(path.name, flags, 0o600, dir_fd=directory)
        with os.fdopen(fd, "w", encoding="ascii") as handle:
            os.fchmod(handle.fileno(), 0o600)
            handle.write(f"{key}\n")
            handle.flush()
            os.fsync(handle.fileno())
    finally:
        os.close(directory)
