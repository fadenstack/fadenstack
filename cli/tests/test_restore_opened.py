"""A restore opens an encrypted backup on the server's own disk, never on the backup's medium.

``faden restore`` decrypts it into ``.restore-opened`` in the install folder, owner-only, and holds a lock
file locked while it runs (``backup_crypto.claim_opened``). It stops before the recovery key is asked for when
that disk has less room than the backup takes, or when another restore holds the lock. A copy whose restore
ended early is removed at the next ``faden`` start; nothing else is.
"""

from __future__ import annotations

import errno
import os
import shutil
import stat
import subprocess
import sys
import textwrap
import time
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from click.testing import CliRunner

from faden_cli import cli as faden
from faden_cli.commands import restore
from faden_cli.core import backup, backup_crypto, backup_key

OWNER_ONLY = 0o700
#: The real os.kill: the suite's conftest makes it do nothing, and Popen.kill on POSIX goes through it.
_KILL = os.kill


class _Config:
    def __init__(self, install: Path) -> None:
        self.install_dir = str(install)
        self.install_path = install


@pytest.fixture
def release() -> Iterator[list[Path]]:
    """Folders a test claimed: unlocked and removed at its end, also when it fails."""
    claimed: list[Path] = []
    yield claimed
    for folder in claimed:
        backup_crypto.close_opened(folder)


def _encrypted(tmp_path: Path) -> tuple[Path, Path, Path]:
    """An install, an encrypted backup on another medium, and the recovery key in a file there."""
    install = tmp_path / "fadenstack"
    install.mkdir()
    folder = tmp_path / "usb" / "20261018T030000Z"
    folder.mkdir(parents=True)
    (folder / ".env.bak").write_text("A=1\n", encoding="utf-8")
    (folder / "faden_backend.dump").write_bytes(b"DUMP")
    backup.write_manifest(
        folder, databases={"faden_backend": "faden_backend.dump"}, env_snapshot=".env.bak", volumes=[],
        migration_heads={},
    )
    key = backup_key.create(install, unattended=True)
    backup_crypto.encrypt_backup(folder, backup_crypto.public_key(key.public), kind="manual")
    (install / backup_key.PENDING_FILE).unlink()
    key_file = tmp_path / "usb" / "key.txt"
    key_file.write_text(key.secret + "\n", encoding="utf-8")
    return install, folder, key_file


def _files(folder: Path) -> list[str]:
    return sorted(p.relative_to(folder).as_posix() for p in folder.rglob("*"))


def _text(result: Any) -> str:
    return " ".join(result.output.split())


def test_a_restore_opens_an_encrypted_backup_in_the_install_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    install, folder, key_file = _encrypted(tmp_path)
    sealed = _files(folder)
    seen: list[tuple[Path, list[str], int]] = []
    real = restore._restore_cmd  # noqa: SLF001

    def restore_cmd(backup_path: Path, source: Path, **kwargs: Any) -> None:
        seen.append((source, _files(folder), stat.S_IMODE(source.parent.stat().st_mode)))
        real(backup_path, source, **kwargs)

    monkeypatch.setattr(restore, "load_config", lambda: _Config(install))
    monkeypatch.setattr(restore, "_restore_cmd", restore_cmd)

    args = [str(folder), "--verify-only", "--key-file", str(key_file)]
    result = CliRunner().invoke(restore.restore_cmd, args)

    assert result.exit_code == 0, result.output
    assert "Checksums OK" in result.output
    [(source, during, mode)] = seen
    assert source == install / backup_crypto.RESTORE_OPENED / "backup"
    assert during == sealed, "nothing decrypted on the backup's medium while the restore runs"
    if os.name != "nt":
        assert mode == OWNER_ONLY
    assert _files(folder) == sealed
    assert not (install / backup_crypto.RESTORE_OPENED).exists(), "removed when the restore ends"


def test_too_little_room_stops_the_restore_before_the_recovery_key_is_asked_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    install, folder, _key_file = _encrypted(tmp_path)
    sealed = _files(folder)
    monkeypatch.setattr(restore, "load_config", lambda: _Config(install))
    monkeypatch.setattr(shutil, "disk_usage", lambda path: SimpleNamespace(total=10, used=0, free=10))

    result = CliRunner().invoke(restore.restore_cmd, [str(folder)])

    assert result.exit_code == 1, result.output
    assert "Opening the encrypted backup takes" in _text(result)
    assert "10 bytes is free there" in _text(result)
    assert "Nothing was changed" in _text(result)
    assert "Recovery key" not in result.output
    assert _files(folder) == sealed, "never opened on the backup's medium instead"
    assert not (install / backup_crypto.RESTORE_OPENED).exists()


def test_an_encrypted_restore_without_an_install_folder_changes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Not the current folder instead, which can be the backup's medium."""
    _install, folder, key_file = _encrypted(tmp_path)
    sealed = _files(folder)
    monkeypatch.chdir(folder)
    monkeypatch.setattr(restore, "load_config", lambda: SimpleNamespace(install_dir="", install_path=folder))

    args = [str(folder), "--verify-only", "--key-file", str(key_file)]
    result = CliRunner().invoke(restore.restore_cmd, args)

    assert result.exit_code == 1, result.output
    assert "takes the install folder that faden.yaml names" in _text(result)
    assert _files(folder) == sealed


def test_a_folder_a_running_restore_holds_stops_another_restore(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, release: list[Path],
) -> None:
    install, folder, key_file = _encrypted(tmp_path)
    held = backup_crypto.claim_opened(install)  # this process holds it
    release.append(held)
    (held / "backup").mkdir()
    (held / "backup" / ".env.bak").write_text("A=1\n", encoding="utf-8")
    monkeypatch.setattr(restore, "load_config", lambda: _Config(install))

    args = [str(folder), "--verify-only", "--key-file", str(key_file)]
    result = CliRunner().invoke(restore.restore_cmd, args)

    assert result.exit_code == 1, result.output
    assert "A restore is running" in _text(result)
    assert (held / "backup" / ".env.bak").exists(), "the running restore's copy stays"


def test_a_running_restores_folder_is_never_removed_and_is_free_once_it_ends(
    tmp_path: Path, release: list[Path],
) -> None:
    held = backup_crypto.claim_opened(tmp_path)
    release.append(held)

    assert held == tmp_path / backup_crypto.RESTORE_OPENED
    assert backup_crypto.remove_left_copy(tmp_path) is None, "its restore holds the lock"
    assert held.is_dir()
    with pytest.raises(backup_crypto.OpenError, match="A restore is running"):
        backup_crypto.claim_opened(tmp_path)
    if os.name != "nt":
        assert stat.S_IMODE((tmp_path / ".faden-restore.lock").stat().st_mode) == 0o600  # noqa: PLR2004

    assert backup_crypto.close_opened(held)
    assert not held.exists()
    release.append(backup_crypto.claim_opened(tmp_path))  # free again


def test_a_restore_keeps_its_lock_after_its_copy_goes_and_never_removes_another_restores_copy(
    tmp_path: Path, release: list[Path],
) -> None:
    """The copy goes once the backup's files are in; the restore holds the lock until it ends."""
    held = backup_crypto.claim_opened(tmp_path)
    release.append(held)
    (held / "backup").mkdir()

    assert backup_crypto.close_opened(held, unlock=False)
    assert not held.exists()
    with pytest.raises(backup_crypto.OpenError, match="A restore is running"):
        backup_crypto.claim_opened(tmp_path)
    assert backup_crypto.close_opened(held)

    other = tmp_path / backup_crypto.RESTORE_OPENED / "backup"  # as another restore holds it
    other.mkdir(parents=True)
    assert backup_crypto.close_opened(held), "nothing of this restore's is left"
    assert other.is_dir(), "a folder this process does not hold stays"


def _no_locks(monkeypatch: pytest.MonkeyPatch) -> None:
    """A file system without locks, such as some network shares."""

    def refuse(*_a: object) -> None:
        raise OSError(errno.ENOLCK, os.strerror(errno.ENOLCK))

    if os.name == "nt":
        import msvcrt  # noqa: PLC0415

        monkeypatch.setattr(msvcrt, "locking", refuse)
    else:
        import fcntl  # noqa: PLC0415

        monkeypatch.setattr(fcntl, "flock", refuse)


def test_a_lock_that_cannot_be_taken_is_told_and_nothing_is_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Not taken for a running restore, and the copy is never removed without its lock."""
    left = tmp_path / backup_crypto.RESTORE_OPENED / "backup"
    left.mkdir(parents=True)
    config = tmp_path / "faden.yaml"
    config.write_text(f"install_dir: {tmp_path.as_posix()}\n", encoding="utf-8")
    monkeypatch.setenv("FADEN_CONFIG", str(config))
    _no_locks(monkeypatch)

    with pytest.raises(OSError, match="lock") as raised:
        backup_crypto.claim_opened(tmp_path)
    assert not isinstance(raised.value, backup_crypto.OpenError)
    faden._remove_left_copy()  # noqa: SLF001

    assert left.is_dir()
    assert "whether a restore runs could not be checked" in " ".join(capsys.readouterr().err.split())


def test_a_copy_an_older_release_left_in_the_backup_that_stays_is_told(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Such as on a read-only medium."""
    install, folder, key_file = _encrypted(tmp_path)
    (folder / backup_crypto.OPENED / "backup").mkdir(parents=True)
    monkeypatch.setattr(restore, "load_config", lambda: _Config(install))
    monkeypatch.setattr(backup_crypto, "close_backup", lambda _dir: None)

    args = [str(folder), "--verify-only", "--key-file", str(key_file)]
    result = CliRunner().invoke(restore.restore_cmd, args)

    assert result.exit_code == 0, result.output
    assert "A decrypted copy an older release left in the backup could not be removed" in _text(result)
    # A path longer than the line is broken inside it: compared without any whitespace.
    assert "".join(str(folder / backup_crypto.OPENED).split()) in "".join(result.output.split())


def _killed_restore(install: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A process that claims *install*'s folder, decrypts into it and is killed: kill -9, a crash."""
    monkeypatch.setattr(os, "kill", _KILL)  # only this test's own child is signalled
    ready = install / "ready"
    src = Path(backup_crypto.__file__).parents[2]
    script = textwrap.dedent(f"""
        import sys, time
        from pathlib import Path
        sys.path.insert(0, {str(src)!r})
        from faden_cli.core import backup_crypto
        folder = backup_crypto.claim_opened(Path({str(install)!r}))
        (folder / "backup").mkdir()
        (folder / "backup" / ".env.bak").write_text("A=1")
        Path({str(ready)!r}).write_text("x")
        time.sleep(60)
    """)
    proc = subprocess.Popen([sys.executable, "-c", script])  # noqa: S603
    try:
        for _ in range(400):
            if ready.exists() or proc.poll() is not None:
                break
            time.sleep(0.05)
        assert ready.exists(), "the stand-in restore started"
        assert backup_crypto.remove_left_copy(install) is None, "never while it runs"
    finally:
        proc.kill()
        proc.wait(timeout=20)
    ready.unlink()
    return install / backup_crypto.RESTORE_OPENED


@pytest.mark.parametrize("left_by", ["a-killed-restore", "no-lock-file"])
def test_a_copy_whose_restore_ended_is_removed_at_the_next_start_and_nothing_else(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], left_by: str,
) -> None:
    install = tmp_path / "fadenstack"
    install.mkdir()
    if left_by == "a-killed-restore":
        left = _killed_restore(install, monkeypatch)
    else:
        left = install / backup_crypto.RESTORE_OPENED
        (left / "backup").mkdir(parents=True)
    assert (left / "backup").is_dir()
    kept = [
        install / ".restore-20261225T000000Z",
        install / ".restore-opened-x",
        install / "backups" / "b" / ".opened",
    ]
    for path in kept:
        path.mkdir(parents=True)
    (install / ".env").write_text("A=1\n", encoding="utf-8")
    config = tmp_path / "faden.yaml"
    config.write_text(f"install_dir: {install.as_posix()}\n", encoding="utf-8")
    monkeypatch.setenv("FADEN_CONFIG", str(config))

    for _ in range(100):  # Windows unlocks a killed process's files soon, not at once
        faden._remove_left_copy()  # noqa: SLF001 -- what every faden command runs first
        if not left.exists():
            break
        time.sleep(0.05)

    assert not left.exists()
    assert "Removed the decrypted backup a restore that ended early left" in capsys.readouterr().err
    assert all(path.is_dir() for path in kept), "only the install's .restore-opened goes"
    assert (install / ".env").is_file()


def test_no_install_folder_no_removal_in_the_current_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / backup_crypto.RESTORE_OPENED / "backup").mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("FADEN_CONFIG", str(tmp_path / "none.yaml"))

    faden._remove_left_copy()  # noqa: SLF001

    assert (tmp_path / backup_crypto.RESTORE_OPENED / "backup").is_dir()


@pytest.mark.skipif(os.name == "nt", reason="a symbolic link to a folder needs extra rights on Windows")
def test_a_link_named_like_the_folder_is_not_followed(tmp_path: Path) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "data").write_text("x", encoding="utf-8")
    (tmp_path / backup_crypto.RESTORE_OPENED).symlink_to(elsewhere, target_is_directory=True)

    assert backup_crypto.remove_left_copy(tmp_path) is None
    assert (elsewhere / "data").is_file()
