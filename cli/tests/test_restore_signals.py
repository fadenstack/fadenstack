"""A restore of an encrypted backup and the signals that end it (backup_crypto.closed_on_signals).

While the restore uses the decrypted copy in the install folder (backup_crypto.RESTORE_OPENED), a closed
terminal (SIGHUP) or a plain kill (SIGTERM) removes that copy, then ends the process as the signal ends it. A
signal the process ignores already (nohup) stays ignored. test_backup_b1.py has the other stopping signals.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import textwrap
import threading
from collections.abc import Iterator
from pathlib import Path

import pytest
from click.testing import CliRunner

from faden_cli.commands import restore as restore_command
from faden_cli.core import backup_crypto

#: The real os.kill: the suite's conftest replaces it for every test (never_touch_real_processes).
_SEND = os.kill

POSIX = pytest.mark.skipif(
    not hasattr(signal, "SIGHUP"),
    reason="SIGHUP, and a signal sent to another process: Linux and macOS only",
)

#: The exit code of the stand-in opening below.
_STOPPED = 3

#: A restore stand-in: a decrypted copy in the install folder, used inside closed_on_signals.
_CHILD = textwrap.dedent(
    """
    import shutil, signal, sys, time
    from pathlib import Path
    from faden_cli.core import backup_crypto
    install, mode = Path(sys.argv[1]), sys.argv[2]
    if mode == "ignored":
        signal.signal(signal.SIGHUP, signal.SIG_IGN)
    if mode == "failing":
        def failing(*_a, **_k):
            raise OSError("the removal fails")
        backup_crypto.shutil.rmtree = failing
    if mode == "slow":
        real = shutil.rmtree
        def slow(*a, **k):
            print("removing", flush=True)
            time.sleep(1)
            real(*a, **k)
        backup_crypto.shutil.rmtree = slow
    folder = backup_crypto.claim_opened(install)
    (folder / "faden_backend.dump").write_bytes(b"DUMP")
    with backup_crypto.closed_on_signals(folder):
        print("ready", flush=True)
        time.sleep(float(sys.argv[3]))
    print("done", flush=True)
    """,
)


@pytest.fixture
def children() -> Iterator[list[subprocess.Popen[str]]]:
    """Started children; one still running when a test ends is killed."""
    started: list[subprocess.Popen[str]] = []
    yield started
    for child in started:
        if child.poll() is None:
            _SEND(child.pid, getattr(signal, "SIGKILL", signal.SIGTERM))
            child.wait(timeout=10)
        if child.stdout is not None:
            child.stdout.close()


def _start(
    started: list[subprocess.Popen[str]],
    folder: Path,
    mode: str,
    seconds: float,
) -> subprocess.Popen[str]:
    src = str(Path(backup_crypto.__file__).resolve().parents[2])
    paths = (src, os.environ.get("PYTHONPATH", ""))
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(p for p in paths if p)}
    child = subprocess.Popen(  # noqa: S603 - this interpreter, a fixed script
        [sys.executable, "-c", _CHILD, str(folder), mode, str(seconds)],
        stdout=subprocess.PIPE,
        text=True,
        env=env,
    )
    started.append(child)
    assert child.stdout is not None
    assert child.stdout.readline().strip() == "ready"
    return child


@POSIX
@pytest.mark.parametrize("name", ["SIGTERM", "SIGHUP"])
def test_a_kill_or_a_closed_terminal_removes_the_decrypted_copy_and_ends_the_process(
    tmp_path: Path,
    name: str,
    children: list[subprocess.Popen[str]],
) -> None:
    sig = getattr(signal, name)
    child = _start(children, tmp_path, "plain", 60)

    _SEND(child.pid, sig)

    assert child.wait(timeout=20) == -sig, "the process ends as the signal ends it"
    assert not (tmp_path / backup_crypto.RESTORE_OPENED).exists()


@POSIX
def test_a_restore_under_nohup_goes_on_when_the_terminal_closes(
    tmp_path: Path,
    children: list[subprocess.Popen[str]],
) -> None:
    child = _start(children, tmp_path, "ignored", 1.5)

    _SEND(child.pid, signal.SIGHUP)
    out, _ = child.communicate(timeout=20)

    assert child.returncode == 0
    assert "done" in out
    # The restore's own end removes it (close_opened), not the signal.
    assert (tmp_path / backup_crypto.RESTORE_OPENED).exists()


@POSIX
def test_the_process_ends_by_the_signal_also_when_the_removal_fails(
    tmp_path: Path,
    children: list[subprocess.Popen[str]],
) -> None:
    child = _start(children, tmp_path, "failing", 60)

    _SEND(child.pid, signal.SIGTERM)

    assert child.wait(timeout=20) == -signal.SIGTERM


@POSIX
def test_a_second_signal_during_the_removal_changes_nothing(
    tmp_path: Path,
    children: list[subprocess.Popen[str]],
) -> None:
    child = _start(children, tmp_path, "slow", 60)
    assert child.stdout is not None

    _SEND(child.pid, signal.SIGTERM)
    assert child.stdout.readline().strip() == "removing"
    _SEND(child.pid, signal.SIGHUP)

    assert child.wait(timeout=20) == -signal.SIGTERM, "ended by the first signal, after the removal"
    assert "removing" not in child.stdout.read(), "one removal"
    assert not (tmp_path / backup_crypto.RESTORE_OPENED).exists()


def test_the_handlers_before_come_back_afterwards(tmp_path: Path) -> None:
    before = {sig: signal.getsignal(sig) for sig in backup_crypto.CLOSING_SIGNALS}
    assert backup_crypto.CLOSING_SIGNALS, "SIGTERM at least, on every platform"

    with backup_crypto.closed_on_signals(tmp_path / backup_crypto.RESTORE_OPENED):
        inside = {sig: signal.getsignal(sig) for sig in backup_crypto.CLOSING_SIGNALS}

    assert all(inside[sig] is not before[sig] for sig in before if before[sig] is not signal.SIG_IGN)
    assert {sig: signal.getsignal(sig) for sig in backup_crypto.CLOSING_SIGNALS} == before


def test_outside_the_main_thread_nothing_changes(tmp_path: Path) -> None:
    before = {sig: signal.getsignal(sig) for sig in backup_crypto.CLOSING_SIGNALS}
    seen: dict[int, object] = {}

    def run() -> None:
        with backup_crypto.closed_on_signals(tmp_path / backup_crypto.RESTORE_OPENED):
            seen.update({sig: signal.getsignal(sig) for sig in backup_crypto.CLOSING_SIGNALS})

    worker = threading.Thread(target=run)
    worker.start()
    worker.join(timeout=10)

    assert seen == before


def test_the_restore_opens_and_uses_the_copy_with_the_handler_in_place(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    default = signal.getsignal(signal.SIGTERM)
    seen: dict[str, object] = {}
    closed: list[Path] = []
    install = tmp_path / "fadenstack"
    folder = install / backup_crypto.RESTORE_OPENED

    def opening(_path: Path, _key: Path | None, into: Path) -> Path:
        seen["opening"] = signal.getsignal(signal.SIGTERM)
        return into / "backup"

    def restoring(_backup: Path, _opened: Path, **_options: object) -> None:
        seen["restoring"] = signal.getsignal(signal.SIGTERM)
        raise SystemExit(_STOPPED)

    def closing(path: Path, **_options: object) -> bool:
        closed.append(path)
        return True

    monkeypatch.setattr(restore_command.backup_crypto, "is_encrypted", lambda _path: True)
    monkeypatch.setattr(restore_command.backup_crypto, "read_index", lambda _path: {})
    monkeypatch.setattr(restore_command.backup_crypto, "close_opened", closing)
    monkeypatch.setattr(restore_command, "load_config", lambda: _Config(install))
    monkeypatch.setattr(restore_command, "_claim_room", lambda _backup, _install: folder)
    monkeypatch.setattr(restore_command, "_open", opening)
    monkeypatch.setattr(restore_command, "_restore_cmd", restoring)

    result = CliRunner().invoke(restore_command.restore_cmd, [str(tmp_path), "--verify-only"])

    assert result.exit_code == _STOPPED
    assert seen["opening"] is not default
    assert seen["restoring"] is seen["opening"]
    assert closed == [folder]
    assert signal.getsignal(signal.SIGTERM) is default


class _Config:
    """The faden.yaml fields an encrypted restore reads before it opens the backup."""

    def __init__(self, install: Path) -> None:
        self.install_dir = str(install)
        self.install_path = install
