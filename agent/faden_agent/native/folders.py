"""The folders a native worker may write to: made fresh by the agent and removed without following links."""

from __future__ import annotations

import logging
import os
import stat
from pathlib import Path

from faden_agent.native.common import NativeError, ensure_private_dir

log = logging.getLogger(__name__)
DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


def restore_dir_access(name: str, directory: int) -> None:
    try:
        mode = os.stat(name, dir_fd=directory, follow_symlinks=False).st_mode
    except FileNotFoundError:
        return
    if stat.S_ISDIR(mode) and mode & 0o700 != 0o700:
        os.chmod(name, 0o700, dir_fd=directory, follow_symlinks=False)


def remove_entry(path: Path, directory: int) -> None:
    """Remove *path*, an entry of the open folder *directory*. A link is removed, never followed.

    What can be removed goes; the first entry that cannot is then raised by its path.
    """
    failed: NativeError | None = None
    try:
        if not stat.S_ISDIR(os.stat(path.name, dir_fd=directory, follow_symlinks=False).st_mode):
            os.unlink(path.name, dir_fd=directory)
            return
        restore_dir_access(path.name, directory)
        inside = os.open(path.name, DIRECTORY_FLAGS, dir_fd=directory)
        try:
            for name in os.listdir(inside):
                try:
                    remove_entry(path / name, inside)
                except NativeError as exc:
                    failed = failed or exc
        finally:
            os.close(inside)
        if failed is None:
            os.rmdir(path.name, dir_fd=directory)
    except FileNotFoundError:
        return
    except (OSError, RecursionError) as exc:
        reason = exc.strerror if isinstance(exc, OSError) else exc
        # repr: the message stays on one line, whatever the entry is called (ASVS 5.0 V16.4.1).
        raise NativeError(f"Could not remove {str(path)!r}: {reason}", code="worker_cleanup_failed") from exc
    if failed is not None:
        raise failed


def fresh_dir(path: Path) -> None:
    """An empty folder of the agent's own (0700) at *path*, whatever was there before."""
    try:
        ensure_private_dir(path.parent)
        parent = os.open(path.parent, DIRECTORY_FLAGS)
        try:
            remove_entry(path, parent)
            os.mkdir(path.name, 0o700, dir_fd=parent)
        finally:
            os.close(parent)
    except OSError as exc:
        raise NativeError(f"Could not create {str(path)!r}: {exc.strerror}", code="worker_cleanup_failed") from exc


def clear_dir(path: Path) -> None:
    """Remove the folder at *path*. What cannot be removed stays, with a warning: the next start refuses it."""
    try:
        parent = os.open(path.parent, DIRECTORY_FLAGS)
        try:
            remove_entry(path, parent)
        finally:
            os.close(parent)
    except FileNotFoundError:
        return
    except (OSError, NativeError) as exc:
        log.warning("%s", exc)
