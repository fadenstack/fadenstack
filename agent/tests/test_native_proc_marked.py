"""marked(): a process that ends while its environment is read is skipped, nothing else is."""

from __future__ import annotations

import os
from typing import Any

import psutil
import pytest

from faden_agent.native import proc

MARK = "dep:1"


class _Uids:
    real = 501


class _FakeProc:
    def __init__(self, pid: int, env_exc: BaseException | None) -> None:
        self.pid = pid
        self._env_exc = env_exc

    def uids(self) -> _Uids:
        return _Uids()

    def environ(self) -> dict[str, str]:
        if self._env_exc is not None:
            raise self._env_exc
        return {proc.MARKER_ENV: MARK}

    def create_time(self) -> float:
        return 1.0


class _Fresh:
    """What ``psutil.Process(pid)`` returns on the re-check."""

    def __init__(self, *, running: bool = True, status: Any = psutil.STATUS_RUNNING,
                 status_exc: BaseException | None = None) -> None:
        self._running, self._status, self._status_exc = running, status, status_exc

    def is_running(self) -> bool:
        return self._running

    def status(self) -> Any:
        if self._status_exc is not None:
            raise self._status_exc
        return self._status


def _setup(monkeypatch: pytest.MonkeyPatch, env_exc: BaseException, fresh: Any) -> None:
    victim = _FakeProc(os.getpid() + 100000, env_exc)
    monkeypatch.setattr(psutil, "process_iter", lambda *a, **k: iter([victim]))
    monkeypatch.setattr(proc, "_pgid", lambda pid: -1)
    monkeypatch.setattr(proc, "alive", lambda p: True)

    def make(pid: int) -> Any:
        if isinstance(fresh, BaseException):
            raise fresh
        return fresh

    monkeypatch.setattr(psutil, "Process", make)


def _marked() -> list[Any]:
    return proc.marked(uid=501, marker=MARK)


def test_systemerror_and_process_gone_is_skipped(monkeypatch: pytest.MonkeyPatch) -> None:
    _setup(monkeypatch, SystemError("proc_environ"), psutil.NoSuchProcess(1))
    assert _marked() == []


def test_systemerror_and_process_live_is_raised(monkeypatch: pytest.MonkeyPatch) -> None:
    _setup(monkeypatch, SystemError("proc_environ"), _Fresh())
    with pytest.raises(SystemError, match="proc_environ"):
        _marked()


def test_systemerror_and_status_check_fails_is_raised(monkeypatch: pytest.MonkeyPatch) -> None:
    _setup(monkeypatch, SystemError("proc_environ"), _Fresh(status_exc=psutil.AccessDenied(1)))
    with pytest.raises(SystemError, match="proc_environ"):
        _marked()


def test_systemerror_and_zombie_is_skipped(monkeypatch: pytest.MonkeyPatch) -> None:
    _setup(monkeypatch, SystemError("proc_environ"), _Fresh(status=psutil.STATUS_ZOMBIE))
    assert _marked() == []


def test_systemerror_and_not_running_is_skipped(monkeypatch: pytest.MonkeyPatch) -> None:
    _setup(monkeypatch, SystemError("proc_environ"), _Fresh(running=False))
    assert _marked() == []


@pytest.mark.parametrize("exc", [psutil.AccessDenied(1), psutil.NoSuchProcess(1), PermissionError()])
def test_existing_error_path_is_unchanged(monkeypatch: pytest.MonkeyPatch, exc: BaseException) -> None:
    _setup(monkeypatch, exc, RuntimeError("must not be consulted"))
    assert _marked() == []
