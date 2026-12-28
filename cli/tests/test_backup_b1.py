"""A backup's .env without a restore, the decrypted copy on a closed terminal, and what the console is told.

- ``faden backup env`` shows or saves a backup's ``.env``, also an encrypted one's: decrypted in memory, nothing
  else opened, nothing written but the file ``--output`` names; the audit trail records who read it.
- A restore of an encrypted backup removes its decrypted copy (the install's ``.restore-opened``) when the
  terminal closes (SIGHUP) or the process is ended (SIGTERM). One a restore of an older release left in a
  backup (``.opened``) is named by ``faden backup`` and ``faden secrets status``.
- A failed backup and the nightly schedule are recorded, so the console tells administrators of a failed night.
"""

from __future__ import annotations

import contextlib
import errno
import os
import signal
import stat
import subprocess
import sys
import textwrap
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from faden_cli.commands import backup as backup_command
from faden_cli.commands import secrets as secrets_command
from faden_cli.core import backend_tool, backup, backup_crypto, backup_key
from faden_cli.core.backup_crypto import RecoveryKey

#: The real os.kill: the suite's conftest makes it do nothing, and Popen.send_signal on POSIX goes through it.
_KILL = os.kill
#: The signals that stop a restore, by name (backup_crypto.STOPPING_SIGNALS).
STOPPING = ("SIGHUP", "SIGTERM", "SIGQUIT", "SIGBREAK")
ENV = (
    "POSTGRES_PASSWORD=pw-in-the-backup\nFADEN_BACKEND_SETTINGS_MASTER_KEY=master-in-the-backup\nOTHER=x\n"
    "export EXPORTED=y\n"
)


class _Config:
    def __init__(self, install: Path) -> None:
        self.install_dir = str(install)
        self.install_path = install
        self.env_path = install / ".env"
        self.profiles: list[str] = []


def _folder(tmp_path: Path) -> Path:
    folder = tmp_path / "fadenstack" / "backups" / "20261222T030000Z"
    folder.mkdir(parents=True)
    (folder / ".env.bak").write_bytes(ENV.encode("utf-8"))  # as the server writes it, on any OS
    (folder / "faden_backend.dump").write_bytes(b"DUMP")
    backup.write_manifest(
        folder, databases={"faden_backend": "faden_backend.dump"}, env_snapshot=".env.bak", volumes=[],
        migration_heads={},
    )
    return folder


def _encrypted(tmp_path: Path) -> tuple[Path, Path, RecoveryKey]:
    folder = _folder(tmp_path)
    install = tmp_path / "fadenstack"
    key = backup_key.create(install, unattended=True)
    (install / backup_key.PENDING_FILE).unlink()  # kept off the server
    backup_crypto.encrypt_backup(folder, backup_crypto.public_key(key.public), kind="nightly")
    return install, folder, key


@pytest.fixture
def events(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    monkeypatch.setattr(backend_tool, "record_event", lambda *a, **k: found.append({"args": a, **k}) or True)
    return found


# ── faden backup env ──────────────────────────────────────────────


def test_env_of_an_encrypted_backup_opens_nothing_else_and_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, events: list[dict[str, Any]],
) -> None:
    install, folder, key = _encrypted(tmp_path)
    monkeypatch.setattr(backup_command, "load_config", lambda: _Config(install))
    before = sorted(p.relative_to(tmp_path) for p in tmp_path.rglob("*"))

    shown = CliRunner().invoke(backup_command.backup_cmd, ["env", str(folder)], input=f"{key.secret}\n")

    assert shown.exit_code == 0, shown.output
    assert ENV in shown.output
    assert sorted(p.relative_to(tmp_path) for p in tmp_path.rglob("*")) == before, "nothing written, no .opened"
    [event] = events
    assert event["args"][:3] == ("backup.env.read", "backup", folder.name)
    meta = event["metadata"]
    assert meta["lines"] == "all" and meta["encrypted"] is True and meta["saved"] is False and meta["by"]
    assert "in-the-backup" not in repr(event), "the audit trail never holds a value"


def test_env_only_the_lines_asked_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, events: list[dict[str, Any]],
) -> None:
    install, folder, key = _encrypted(tmp_path)
    monkeypatch.setattr(backup_command, "load_config", lambda: _Config(install))
    keyfile = tmp_path / "usb.txt"
    keyfile.write_text(key.secret + "\n", encoding="utf-8")

    result = CliRunner().invoke(backup_command.backup_cmd, [
        "env", str(folder), "--key-file", str(keyfile),
        "--only", "FADEN_BACKEND_SETTINGS_MASTER_KEY", "--only", "NOT_THERE", "--only", "EXPORTED",
    ])

    assert result.exit_code == 0, result.output
    assert "FADEN_BACKEND_SETTINGS_MASTER_KEY=master-in-the-backup" in result.output
    assert "export EXPORTED=y" in result.output
    assert "pw-in-the-backup" not in result.output
    assert "Not in this .env: NOT_THERE" in result.output
    assert events[0]["metadata"]["lines"] == ["EXPORTED", "FADEN_BACKEND_SETTINGS_MASTER_KEY", "NOT_THERE"]


def test_env_saved_to_a_new_file_readable_by_the_owner_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, events: list[dict[str, Any]],
) -> None:
    folder = _folder(tmp_path)  # a backup made before the install had a key: read as it is
    monkeypatch.setattr(backup_command, "load_config", lambda: _Config(tmp_path / "fadenstack"))
    target = tmp_path / "out" / "env.txt"
    target.parent.mkdir()

    result = CliRunner().invoke(backup_command.backup_cmd, ["env", str(folder), "--output", str(target)])

    assert result.exit_code == 0, result.output
    assert target.read_text(encoding="utf-8") == ENV
    assert "pw-in-the-backup" not in result.output
    if os.name != "nt":
        assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert events[0]["metadata"]["saved"] is True and events[0]["metadata"]["encrypted"] is False

    again = CliRunner().invoke(backup_command.backup_cmd, ["env", str(folder), "--output", str(target)])
    assert again.exit_code == 1 and "exists already" in " ".join(again.output.split())
    assert target.read_text(encoding="utf-8") == ENV, "an existing file is never replaced"


def test_env_writes_a_new_file_only_and_follows_no_link(tmp_path: Path) -> None:
    """O_EXCL: a file that appeared since the check, or a link (also one that points nowhere), is refused."""
    from faden_cli.core.private_files import write_new_private  # noqa: PLC0415

    there = tmp_path / "there.txt"
    there.write_text("kept", encoding="utf-8")
    with pytest.raises(FileExistsError):
        write_new_private(there, b"KEY=value\n")
    assert there.read_text(encoding="utf-8") == "kept"
    if os.name != "nt":
        link, aim = tmp_path / "link.txt", tmp_path / "elsewhere" / "aim.txt"
        aim.parent.mkdir()
        link.symlink_to(aim)  # points nowhere yet
        with pytest.raises(FileExistsError):
            write_new_private(link, b"KEY=value\n")
        assert not aim.exists(), "not written through the link"


def test_env_records_a_save_once_it_is_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, events: list[dict[str, Any]],
) -> None:
    folder = _folder(tmp_path)
    monkeypatch.setattr(backup_command, "load_config", lambda: _Config(tmp_path / "fadenstack"))

    def appeared(path: Path, data: bytes, **_: Any) -> Path:
        raise FileExistsError(str(path))

    monkeypatch.setattr(backup_command, "write_new_private", appeared)

    result = CliRunner().invoke(
        backup_command.backup_cmd, ["env", str(folder), "--output", str(tmp_path / "env.txt")],
    )

    # Folded: without a terminal, rich wraps at 80 columns, also inside a message.
    assert result.exit_code == 1 and "could not be written" in " ".join(result.output.split())
    assert [e["metadata"]["saved"] for e in events] == [False], "read, and not saved"


@pytest.mark.skipif(os.name == "nt", reason="the user database is POSIX's")
def test_env_names_the_account_from_the_user_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, events: list[dict[str, Any]],
) -> None:
    import pwd  # noqa: PLC0415

    folder = _folder(tmp_path)
    monkeypatch.setattr(backup_command, "load_config", lambda: _Config(tmp_path / "fadenstack"))
    for name in ("LOGNAME", "USER", "LNAME", "USERNAME"):
        monkeypatch.setenv(name, "someone-else")

    CliRunner().invoke(backup_command.backup_cmd, ["env", str(folder)])

    assert events[0]["metadata"]["by"] == pwd.getpwuid(os.geteuid()).pw_name


def test_env_refuses_a_folder_that_is_no_backup_and_a_wrong_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, events: list[dict[str, Any]],
) -> None:
    install, folder, _key = _encrypted(tmp_path)
    monkeypatch.setattr(backup_command, "load_config", lambda: _Config(install))
    plain = tmp_path / "plain"
    plain.mkdir()
    no_backup = CliRunner().invoke(backup_command.backup_cmd, ["env", str(plain)])
    assert no_backup.exit_code == 1 and "is not a backup" in " ".join(no_backup.output.split())

    wrong = CliRunner().invoke(
        backup_command.backup_cmd, ["env", str(folder)],
        input="\n".join([RecoveryKey.generate().secret] * 3) + "\n",
    )
    assert wrong.exit_code == 1 and "does not open with that key" in " ".join(wrong.output.split())
    assert events == [], "nothing read, nothing recorded"


def test_env_of_a_backup_without_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, events: list[dict[str, Any]],
) -> None:
    folder = _folder(tmp_path)
    (folder / ".env.bak").unlink()
    monkeypatch.setattr(backup_command, "load_config", lambda: _Config(tmp_path / "fadenstack"))
    result = CliRunner().invoke(backup_command.backup_cmd, ["env", str(folder)])
    assert result.exit_code == 1 and "holds no .env" in " ".join(result.output.split())
    assert events == []


def test_read_file_decrypts_into_memory_only(tmp_path: Path) -> None:
    _install, folder, key = _encrypted(tmp_path)
    assert backup_crypto.read_file(folder, ".env.bak", key).decode("utf-8") == ENV
    assert not (folder / backup_crypto.OPENED).exists()
    with pytest.raises(backup_crypto.OpenError, match="encrypted to the key"):
        backup_crypto.read_file(folder, ".env.bak", RecoveryKey.generate())


# ── The decrypted copy on a closed terminal ───────────────────────


@pytest.mark.parametrize("name", [n for n in STOPPING if hasattr(signal, n)])
def test_a_closing_signal_removes_the_copy_then_ends_as_the_signal_does(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str,
) -> None:
    signum = getattr(signal, name)
    folder = backup_crypto.claim_opened(tmp_path)
    (folder / "backup").mkdir(parents=True)
    (folder / "backup" / ".env.bak").write_text(ENV, encoding="utf-8")
    sent, ended = _ending(monkeypatch)
    before = signal.getsignal(signum)

    with _interrupt_kept(), backup_crypto.closed_on_signals(folder):
        handler = signal.getsignal(signum)
        assert callable(handler)
        handler(signum, None)
        assert not folder.exists()
        assert signal.getsignal(signum) == signal.SIG_DFL, "the signal then ends the process as it would have"

    assert sent == [signum]
    assert ended == [128 + signum]
    assert signal.getsignal(signum) == before, "the previous handler is back once the restore ends"
    assert backup_crypto.close_opened(backup_crypto.claim_opened(tmp_path)), "and the lock is free"


def _ending(monkeypatch: pytest.MonkeyPatch) -> tuple[list[int], list[int]]:
    """The signals the handler sends itself and the exit codes it ends with, in place of ending the tests."""
    sent: list[int] = []
    ended: list[int] = []
    monkeypatch.setattr(backup_crypto.os, "kill", lambda _pid, sig: sent.append(sig))
    monkeypatch.setattr(backup_crypto.os, "_exit", ended.append)
    return sent, ended


@contextlib.contextmanager
def _interrupt_kept() -> Iterator[None]:
    """The handler ignores Ctrl+C on its way out; the tests get theirs back."""
    before = signal.getsignal(signal.SIGINT)
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, before)


def test_a_further_signal_during_the_removal_is_ignored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    signum = backup_crypto.CLOSING_SIGNALS[-1]
    folder = backup_crypto.claim_opened(tmp_path)
    _ending(monkeypatch)
    during: list[list[object]] = []
    real_close = backup_crypto.close_opened

    def close(path: Path, **kwargs: bool) -> bool:
        during.append([signal.getsignal(sig) for sig in (*backup_crypto.STOPPING_SIGNALS, signal.SIGINT)])
        return real_close(path, **kwargs)

    monkeypatch.setattr(backup_crypto, "close_opened", close)
    with _interrupt_kept(), backup_crypto.closed_on_signals(folder):
        signal.getsignal(signum)(signum, None)

    assert during == [[signal.SIG_IGN] * (len(backup_crypto.STOPPING_SIGNALS) + 1)]
    assert not folder.exists()


def test_the_process_ends_by_the_signal_also_when_the_removal_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    signum = backup_crypto.CLOSING_SIGNALS[-1]
    folder = backup_crypto.claim_opened(tmp_path)
    sent, ended = _ending(monkeypatch)

    def fail(*_a: object, **_k: object) -> bool:
        raise OSError(errno.EBUSY, "busy")

    monkeypatch.setattr(backup_crypto, "close_opened", fail)
    with _interrupt_kept(), backup_crypto.closed_on_signals(folder), pytest.raises(OSError, match="busy"):
        signal.getsignal(signum)(signum, None)

    assert sent == [signum]
    assert ended == [128 + signum]
    monkeypatch.undo()
    assert backup_crypto.close_opened(folder)


def test_a_signal_handled_outside_python_is_left_as_it_is(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``signal.getsignal`` gives None for a handler a host program set: the restore leaves it."""
    signum = backup_crypto.CLOSING_SIGNALS[-1]
    real_get = signal.getsignal
    monkeypatch.setattr(signal, "getsignal", lambda sig: None if sig == signum else real_get(sig))
    before = real_get(signum)

    with backup_crypto.closed_on_signals(tmp_path / backup_crypto.RESTORE_OPENED):
        assert real_get(signum) == before


def test_a_signal_ignored_before_the_restore_stays_ignored(tmp_path: Path) -> None:
    """`nohup faden restore`: a closed terminal does not stop it."""
    signum = backup_crypto.CLOSING_SIGNALS[-1]
    before = signal.signal(signum, signal.SIG_IGN)
    try:
        with backup_crypto.closed_on_signals(tmp_path / backup_crypto.RESTORE_OPENED):
            assert signal.getsignal(signum) == signal.SIG_IGN
        assert signal.getsignal(signum) == signal.SIG_IGN
    finally:
        signal.signal(signum, before)


@pytest.mark.skipif(not hasattr(signal, "SIGHUP"), reason="POSIX signals: a closed terminal sends SIGHUP")
@pytest.mark.parametrize("name", ["SIGHUP", "SIGTERM"])
def test_a_real_signal_to_a_waiting_restore_leaves_no_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str,
) -> None:
    monkeypatch.setattr(os, "kill", _KILL)  # only this test's own child is signalled
    folder = tmp_path / backup_crypto.RESTORE_OPENED
    ready = tmp_path / "ready"
    script = textwrap.dedent(f"""
        import signal, sys, time
        from pathlib import Path
        # As started from a terminal: a test run started with nohup, say, passes its ignored signals on.
        for sig in (signal.SIGHUP, signal.SIGTERM):
            signal.signal(sig, signal.SIG_DFL)
        from faden_cli.core import backup_crypto
        folder = backup_crypto.claim_opened(Path({str(tmp_path)!r}))
        (folder / "backup").mkdir()
        with backup_crypto.closed_on_signals(folder):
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
        _KILL(proc.pid, getattr(signal, name))  # the real kill, whatever this process has patched
        code = proc.wait(timeout=20)
    finally:
        proc.kill()
    assert code == -getattr(signal, name)
    assert not folder.exists()


def test_a_copy_left_behind_is_named_by_backup_and_secrets_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    install = tmp_path / "fadenstack"
    left = install / "backups" / "20261220T030000Z" / backup_crypto.OPENED
    left.mkdir(parents=True)
    (install / "backups" / "20261221T030000Z").mkdir()
    assert backup_crypto.leftover_copies(install / "backups") == [left]
    assert backup_crypto.leftover_copies(tmp_path / "none") == []

    (install / ".env").write_text("A=1\n", encoding="utf-8")
    monkeypatch.setattr(secrets_command, "load_config", lambda: _Config(install))
    status = CliRunner().invoke(secrets_command.secrets_group, ["status"])
    assert "left a decrypted copy" in status.output and str(left) in status.output.replace("\n", "")


# ── What the console is told ──────────────────────────────────────


def _backup_run(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, outcome: Any) -> None:
    install = tmp_path / "fadenstack"
    install.mkdir(exist_ok=True)
    cfg = _Config(install)
    monkeypatch.setattr(backup_command, "load_config", lambda: cfg)
    monkeypatch.setattr(backup_command, "build_context_from_config", lambda _cfg: object())
    monkeypatch.setattr(backup_command, "create_backup", outcome)


def test_a_failed_backup_is_recorded_with_its_kind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, events: list[dict[str, Any]],
) -> None:
    failed = backup.BackupResult(backup_dir=tmp_path, ok=False, errors=["pg_dump failed for faden_backend: no space left on device"])
    _backup_run(monkeypatch, tmp_path, lambda *_a, **_k: failed)

    result = CliRunner().invoke(backup_command.backup_cmd, ["-y", "--kind", "nightly"])

    assert result.exit_code == 1
    [event] = events
    assert event["args"][:3] == ("backup.failed", "install", "nightly")
    assert event["metadata"] == {"kind": "nightly", "errors": failed.errors} and event["severity"] == "high"


def test_a_backup_stopped_on_the_way_is_recorded_by_its_kind_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, events: list[dict[str, Any]],
) -> None:
    def stops(*_a: object, **_k: object) -> None:
        raise OSError(28, "No space left on device: /secret/path")

    _backup_run(monkeypatch, tmp_path, stops)
    result = CliRunner().invoke(backup_command.backup_cmd, ["-y", "--kind", "nightly"])
    assert result.exit_code != 0
    assert [e["metadata"] for e in events] == [{"kind": "nightly", "errors": ["stopped: OSError"]}]

    events.clear()

    def exits(*_a: object, **_k: object) -> None:
        sys.exit(1)

    _backup_run(monkeypatch, tmp_path, exits)
    assert CliRunner().invoke(backup_command.backup_cmd, ["-y"]).exit_code == 1
    assert [e["metadata"] for e in events] == [{"kind": "manual", "errors": ["stopped: SystemExit"]}]


def test_switching_the_nightly_backup_on_and_off_is_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, events: list[dict[str, Any]],
) -> None:
    from faden_cli.core import schedule  # noqa: PLC0415

    monkeypatch.setattr(backup_command, "load_config", lambda: _Config(tmp_path))
    monkeypatch.setattr(schedule, "available", lambda: True)
    monkeypatch.setattr(schedule, "install", lambda **_k: ("systemd", []))
    monkeypatch.setattr(schedule, "remove", lambda: True)

    on = CliRunner().invoke(backup_command.backup_cmd, ["schedule", "--at", "01:30", "--retain", "14"])
    off = CliRunner().invoke(backup_command.backup_cmd, ["schedule", "--off"])

    assert on.exit_code == 0 and off.exit_code == 0, on.output + off.output
    assert [(e["args"][0], e["metadata"]) for e in events] == [
        ("backup.schedule", {"on": True, "at": "01:30", "retain": 14}),
        ("backup.schedule", {"on": False}),
    ]
