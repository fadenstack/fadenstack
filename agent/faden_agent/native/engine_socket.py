"""The Unix socket an engine serves on, and when the agent may use it.

An engine has no TCP port of its own: ``vllm serve --uds`` makes a socket in the worker's folder
(``NativePaths.engine_socket``), and only the agent's account can enter that folder. The model proxy, the
metrics pass-through and the readiness check all connect through :class:`EngineSocket`, which looks before each
connection (ASVS 5.0 V13.2.1):

- the folder is a real folder of this account with mode 0700;
- the entry is a socket of this account that no other account may open;
- once the engine was ready, it is still the socket recorded then (device and inode), so one that something
  else put there is refused, also by an agent that adopts the engine after a restart.

The server knows the engine by a number (``port`` in ``start_native_worker``, ``internal_port`` in
``model_tls_route``). It stays the engine's name in the records and the routes; nothing listens on it.
"""

from __future__ import annotations

import asyncio
import os
import stat
from dataclasses import dataclass, replace
from pathlib import Path


class SocketRefused(ConnectionError):
    """The engine's socket is not the one the agent may use."""


@dataclass(frozen=True)
class EngineSocket:
    path: Path
    #: (device, inode) of the socket, recorded when the engine became ready; None before that.
    made: tuple[int, int] | None = None

    def _look(self) -> os.stat_result:
        """The socket's own entry (no link followed); raises :class:`SocketRefused` with the reason."""
        try:
            folder = os.lstat(self.path.parent)
            entry = os.lstat(self.path)
        except OSError as exc:
            raise SocketRefused(f"its socket cannot be found ({exc.strerror})") from exc
        if not stat.S_ISDIR(folder.st_mode) or folder.st_uid != os.getuid():
            raise SocketRefused("the folder of its socket is not this account's own")
        if stat.S_IMODE(folder.st_mode) != 0o700:
            raise SocketRefused(f"the folder of its socket has mode {stat.S_IMODE(folder.st_mode):04o}, not 0700")
        if not stat.S_ISSOCK(entry.st_mode) or entry.st_uid != os.getuid():
            raise SocketRefused("what is at its socket's path is not a socket of this account")
        if entry.st_mode & 0o077:
            raise SocketRefused(f"its socket has mode {stat.S_IMODE(entry.st_mode):04o}: other accounts could open it")
        if self.made is not None and (entry.st_dev, entry.st_ino) != self.made:
            raise SocketRefused("the socket at its path is not the one it made")
        return entry

    def problem(self) -> str | None:
        """Why the agent may not use the socket now, or None."""
        try:
            self._look()
        except SocketRefused as exc:
            return str(exc)
        return None

    def recorded(self) -> EngineSocket:
        """This socket with what identifies it, for the record of an engine that is ready."""
        entry = self._look()
        return replace(self, made=(entry.st_dev, entry.st_ino))

    async def connect(self) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        self._look()
        return await asyncio.open_unix_connection(str(self.path))


def folder_problem(folder: Path) -> str | None:
    """Why *folder* is no place for a socket: an account other than root and this one could replace part of its path.

    Every folder above it must belong to root or to this account and be writable by its owner only. A folder
    others may write to passes only with the sticky bit (``/tmp``), where they cannot touch what is not theirs.
    """
    try:
        current = Path(os.path.realpath(folder, strict=True))
        while True:
            entry = os.lstat(current)
            if entry.st_uid not in (0, os.getuid()):
                return f"{current} belongs to another account"
            if entry.st_mode & 0o022 and not entry.st_mode & stat.S_ISVTX:
                return f"{current} can be written by other accounts"
            if current == current.parent:
                return None
            current = current.parent
    except OSError as exc:
        return f"{exc.filename or folder} cannot be read ({exc.strerror})"
