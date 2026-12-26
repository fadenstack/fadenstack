"""Every way out of a restore between its swap and the drop of the old databases goes back.

After the swap a restore puts the backup's ``.env`` and files in and starts everything. Every error there,
a step that ends the process, Ctrl+C and the other signals a process can catch go back the one way
(``restore._swap_in``), a full disk while the keys' files are written (``ComposeContext.write_secret_files``)
too. Going back runs each of its steps whatever the one before did, and starts the install once its
databases and files are back.

The database steps are faked; the ``.env``, the keys' files, the kept copies and the going back are real.
"""

from __future__ import annotations

import errno
import signal
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from click.testing import CliRunner

from faden_cli.commands import restore
from faden_cli.core import (
    backend_tool,
    backup,
    backup_crypto,
    compose,
    env_gen,
    key_check,
    provenance_keys,
    restore_swap,
    secret_files,
)
from faden_cli.core.backup import EnvSnapshot, Prepared
from faden_cli.core.compose import ComposeContext
from faden_cli.core.env_gen import read_env_file, write_env_file

SHARED = Path(__file__).resolve().parents[2] / "shared"
MASTER, CHAT, MCP, PEPPER = (
    "FADEN_BACKEND_SETTINGS_MASTER_KEY", "FADEN_GATEWAY_ENCRYPTION_KEY", "FADEN_MCP_ENCRYPTION_KEY",
    "FADEN_BACKEND_CREDENTIAL_PEPPER",
)
#: Langfuse's keys seal its own data; a restore needs them in the backup's .env (env_gen.lost_data_keys).
LANGFUSE = {"LANGFUSE_SALT": "salt", "LANGFUSE_ENCRYPTION_KEY": "0" * 64}
LIVE = {MASTER: "master-key-now", CHAT: "chat-key-now", MCP: "mcp-key-now", PEPPER: "pepper-now", **LANGFUSE}
#: The signals besides Ctrl+C that a restore catches.
STOPS = restore._STOPS  # noqa: SLF001
BACKUP = {
    MASTER: "the-backups-master-key", CHAT: "the-backups-chat-key", MCP: "the-backups-mcp-key",
    PEPPER: "the-backups-pepper", **LANGFUSE,
}


def _raise(exc: BaseException) -> Any:
    def inner(*_a: object, **_k: object) -> None:
        raise exc
    return inner


def _raise_once(exc: BaseException, then: Any) -> Any:
    """Fails the first call as *exc*, then calls *then*: a step that fails once, and works when going back."""
    calls = SimpleNamespace(n=0)

    def inner(*a: object, **k: object) -> Any:
        calls.n += 1
        if calls.n == 1:
            raise exc
        return then(*a, **k)
    return inner


def _disk_full_at_the_swap(install: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    real_swap_in = restore_swap.swap_in

    def swap_in(*a: object, **k: object) -> Any:
        install.disk.full = True
        return real_swap_in(*a, **k)

    monkeypatch.setattr(restore_swap, "swap_in", swap_in)


@pytest.fixture
def install(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """An install with its keys' files written, and a backup with other keys.

    ``state.steps`` records the swap, the swap back, the drop and each start; ``state.disk.full`` makes every
    write of a key's file fail as on a full disk.
    """
    root = tmp_path / "install"
    root.mkdir()
    (root / "docker-compose.yaml").write_text(
        (SHARED / "docker-compose.yaml").read_text(encoding="utf-8"), encoding="utf-8",
    )
    write_env_file(root / ".env", LIVE)
    ctx = ComposeContext(
        compose_files=[root / "docker-compose.yaml"], env_file=root / ".env", project_dir=root,
    )
    ctx.write_secret_files()
    (source := tmp_path / "backup").mkdir()
    write_env_file(source / ".env.bak", BACKUP)
    state = SimpleNamespace(root=root, source=source, steps=[], disk=SimpleNamespace(full=False, free_at=""))

    real_write_private = secret_files.write_private

    def write_private(path: Path, data: bytes, **kwargs: Any) -> None:
        if state.disk.full:
            raise OSError(errno.ENOSPC, "No space left on device", str(path))
        real_write_private(path, data, **kwargs)

    def step(name: str, result: Any = None) -> Any:
        def inner(*_a: object, **_k: object) -> Any:
            state.steps.append(name)
            if state.disk.free_at == name:
                state.disk.full = False
            if name == "swap_in":
                return [restore_swap.Swapped("faden_backend", True)]
            return result
        return inner

    def restore_env(_backup: Path, env_path: Path, *, taken: EnvSnapshot, **_: object) -> bool:
        env_path.write_bytes(taken.env)  # what the restore read before anything stopped
        return True

    def sync_postgres_password(ctx: ComposeContext, env_path: Path) -> None:
        """Its `docker compose up postgres`, which writes the keys' files first (ComposeContext.base_cmd)."""
        ctx.write_secret_files()

    def up(ctx: ComposeContext, *, services: list[str] | None = None, **_: object) -> int:
        ctx.write_secret_files()
        state.steps.append(("up", services))
        return 0

    prepared = Prepared(["faden_backend"], {"faden_backend": 1}, [], [])
    monkeypatch.setattr(secret_files, "write_private", write_private)
    monkeypatch.setattr(restore, "load_config", lambda: SimpleNamespace(profiles=[]))
    monkeypatch.setattr(restore, "build_context_from_config", lambda cfg: ctx)
    monkeypatch.setattr(
        restore, "read_manifest",
        lambda path: {"databases": {"faden_backend": {}}, "volumes": [], "env_snapshot": ".env.bak"},
    )
    monkeypatch.setattr(restore, "verify_backup", lambda path, manifest: [])
    monkeypatch.setattr(restore, "service_names", lambda ctx: ["nginx", "postgres", "backend"])
    monkeypatch.setattr(restore, "compose_stop", lambda *a, **k: 0)
    monkeypatch.setattr(restore, "compose_restart", lambda *a, **k: 0)
    monkeypatch.setattr(restore, "compose_up", up)
    monkeypatch.setattr(restore, "compose_ps", lambda ctx: [])
    monkeypatch.setattr(restore, "prepare_restore", lambda *a, **k: prepared)
    monkeypatch.setattr(restore_swap, "swap_in", step("swap_in"))
    monkeypatch.setattr(restore_swap, "swap_back", step("swap_back", []))
    monkeypatch.setattr(restore_swap, "drop_old", step("drop_old", []))
    monkeypatch.setattr(restore, "restore_env", restore_env)
    monkeypatch.setattr(restore, "_sync_postgres_password", sync_postgres_password)
    monkeypatch.setattr(restore, "_regenerate_rmq_definitions", lambda *a, **k: None)
    monkeypatch.setattr(env_gen, "fill_required_env", lambda *a, **k: [])
    monkeypatch.setattr(provenance_keys, "ensure_step", lambda *a, **k: None)
    monkeypatch.setattr(backend_tool, "record_event", lambda *a, **k: True)
    return state


def _restore(install: SimpleNamespace) -> tuple[Any, str]:
    result = CliRunner().invoke(restore.restore_cmd, [str(install.source), "-y"])
    return result, " ".join(result.output.split())


def _key_file(install: SimpleNamespace, name: str) -> str:
    return (install.root / "secrets" / name).read_text(encoding="utf-8")


def _went_back(install: SimpleNamespace, result: Any, text: str) -> None:
    """The install as before the restore: its databases, .env and keys' files, and started again."""
    assert result.exit_code == 1, result.output
    assert isinstance(result.exception, SystemExit), "the restore ended with its own exit, not an error"
    assert "Restore complete." not in text
    assert "swap_back" in install.steps and "drop_old" not in install.steps
    assert read_env_file(install.root / ".env") == LIVE, "the .env went back"
    assert _key_file(install, MASTER) == "master-key-now"
    assert _key_file(install, CHAT) == "chat-key-now"
    assert not list(install.root.glob(".restore-*")), "the kept copies removed once everything went back"
    assert install.steps[-1] == ("up", None), "the install before the restore started again"
    assert "is running again" in text


def test_a_restore_without_errors_drops_the_old_databases(install: SimpleNamespace) -> None:
    result, text = _restore(install)

    assert result.exit_code == 0, result.output
    assert "Restore complete." in text
    assert install.steps.index("drop_old") > install.steps.index("swap_in")
    assert "swap_back" not in install.steps
    assert _key_file(install, MASTER) == "the-backups-master-key"


def test_a_key_file_that_cannot_be_written_after_the_swap_goes_back(
    install: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A full disk at the first key file after the swap."""
    install.disk.free_at = "swap_back"
    _disk_full_at_the_swap(install, monkeypatch)

    result, text = _restore(install)

    _went_back(install, result, text)
    assert "after the databases were swapped failed: the keys' files could not be written" in text
    assert "No space left on device" in text
    assert "Everything the restore changed went back" in text


def test_a_disk_that_stays_full_still_goes_back(
    install: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Going back writes the files it kept only where they changed: the keys' files never did."""
    _disk_full_at_the_swap(install, monkeypatch)

    result, text = _restore(install)

    _went_back(install, result, text)
    assert "No space left on device" in text


@pytest.mark.parametrize(
    ("target", "name", "exc", "said"),
    [
        (restore, "restore_env", OSError(errno.ENOSPC, "No space left on device"),
         f"[Errno {errno.ENOSPC}] No space left on device"),
        (env_gen, "fill_required_env", RuntimeError("could not read .env"), "could not read .env"),
        (restore, "_regenerate_rmq_definitions", OSError(errno.EACCES, "Permission denied"),
         f"[Errno {errno.EACCES}] Permission denied"),
        (provenance_keys, "ensure_step", SystemExit(1), "it stopped with the error above"),
        (key_check, "check_and_record", RuntimeError("the backend did not answer"),
         "the backend did not answer"),
        (restore, "_sync_env", OSError(errno.EIO, "Input/output error"),
         f"[Errno {errno.EIO}] Input/output error"),
    ],
    ids=["env", "required-keys", "rabbitmq", "provenance-exits", "key-check", "sync"],
)
def test_every_step_after_the_swap_goes_back_when_it_fails(  # noqa: PLR0917 -- pytest passes them so
    install: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, target: object, name: str,
    exc: BaseException, said: str,
) -> None:
    monkeypatch.setattr(target, name, _raise_once(exc, getattr(target, name)))

    result, text = _restore(install)

    _went_back(install, result, text)
    assert f"A step after the databases were swapped failed: {said}" in text


def test_ctrl_c_after_the_swap_goes_back(install: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    real_up = restore.compose_up
    calls = SimpleNamespace(starts=0)

    def up(ctx: ComposeContext, *, services: list[str] | None = None, **kwargs: object) -> int:
        if services is None:
            calls.starts += 1
            if calls.starts == 1:
                raise KeyboardInterrupt
        return real_up(ctx, services=services, **kwargs)

    monkeypatch.setattr(restore, "compose_up", up)
    result, text = _restore(install)

    _went_back(install, result, text)
    assert "The restore was interrupted after the databases were swapped" in text


def test_going_back_runs_every_step_when_one_of_them_fails(
    install: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stop that ends the process and a database start that fails: the databases and .env still go back."""
    real_up = restore.compose_up
    calls = SimpleNamespace(stops=0, starts=0)

    def stop(*_a: object, **_k: object) -> int:
        calls.stops += 1
        if calls.stops > 1:  # the first one is the restore's, before the swap
            raise SystemExit(1)
        return 0

    def up(ctx: ComposeContext, *, services: list[str] | None = None, **kwargs: object) -> int:
        if services is None:
            calls.starts += 1
            if calls.starts == 1:
                return 1  # the restored install does not become healthy
        elif "swap_back" not in install.steps and calls.starts:
            raise RuntimeError("the database server did not answer")
        return real_up(ctx, services=services, **kwargs)

    monkeypatch.setattr(restore, "compose_stop", stop)
    monkeypatch.setattr(restore, "compose_up", up)
    result, text = _restore(install)

    assert result.exit_code == 1, result.output
    assert isinstance(result.exception, SystemExit)
    assert "did not become healthy" in text
    assert "swap_back" in install.steps and "drop_old" not in install.steps
    assert read_env_file(install.root / ".env") == LIVE
    assert "Not everything went back as it was before the restore" in text
    assert "stopping the services: it stopped with the error above" in text
    assert "starting the database server: the database server did not answer" in text
    assert "What the restore replaced is kept in" in text, "named, since not everything went back"
    assert install.steps[-1] == ("up", None) and "is running again" in text


def test_an_error_that_looks_like_markup_is_said_as_it_is(
    install: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Rich reads [/...] as a closing tag and stops on one it did not open: that must not stop going back."""
    monkeypatch.setattr(restore, "restore_env", _raise(OSError("cannot write [/mnt/disk] [bold]here")))

    result, text = _restore(install)

    _went_back(install, result, text)
    assert "cannot write [/mnt/disk] [bold]here" in text


def test_a_key_file_error_is_raised_for_a_restore_that_can_go_back(
    install: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Another command that starts services ends the process (test_key_files_kept); a restore goes back."""
    ran: list[list[str]] = []
    monkeypatch.setattr(compose, "_run", lambda cmd, **_k: ran.append(cmd))
    monkeypatch.setattr(compose.shutil, "which", lambda name: "docker")
    ctx = ComposeContext(
        compose_files=[install.root / "docker-compose.yaml"], env_file=install.root / ".env",
        project_dir=install.root, raise_key_file_errors=True,
    )
    # A key the key record does not list, so the write is not refused first (core/secret_files.py, replaced).
    write_env_file(install.root / ".env", {**LIVE, "FADEN_PROVENANCE_HASH_KEYS": "new-hash-keys"})
    install.disk.full = True

    with pytest.raises(secret_files.SecretFileError, match=r"the keys' files could not be written.*No space"):
        compose.up(ctx)

    assert ran == [], "nothing ran"



def test_a_closed_pipe_while_going_back_does_not_stop_it(
    install: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`faden restore ... | tee log`, then Ctrl+C: the restore goes on, tee does not, and its pipe closes."""
    def fails(_ctx: object) -> None:
        stream = sys.stdout  # the test runner's, which the console writes to
        real_write = stream.write

        def write(text: str) -> int:
            if "Putting everything back" in text:
                raise BrokenPipeError(errno.EPIPE, "Broken pipe")
            return real_write(text)

        monkeypatch.setattr(stream, "write", write)
        raise OSError(errno.EIO, "Input/output error")

    monkeypatch.setattr(restore, "_sync_env", fails)

    result, text = _restore(install)

    _went_back(install, result, text)
    assert "Putting everything back" not in text, "the line that failed is dropped"


@pytest.mark.parametrize("sig", STOPS, ids=lambda sig: signal.Signals(sig).name)
def test_a_signal_after_the_swap_goes_back(
    install: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, sig: int,
) -> None:
    """A kill, a closed terminal, SIGQUIT or Ctrl+Break: by default they ended the process at once."""
    def stopped(_ctx: object) -> None:
        handler = signal.getsignal(sig)
        assert callable(handler), "a handler, not the default that ends the process at once"
        handler(sig, None)

    monkeypatch.setattr(restore, "_sync_env", stopped)

    result, text = _restore(install)

    _went_back(install, result, text)
    assert f"The restore was stopped by {signal.Signals(sig).name}" in text


@pytest.mark.parametrize(
    ("sig", "said"),
    [(signal.SIGINT, "The restore was interrupted after"), (signal.SIGTERM, "stopped by SIGTERM (a kill)")],
    ids=["ctrl-c", "kill"],
)
def test_a_stop_during_the_swap_waits_for_it_then_goes_back(
    install: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, sig: int, said: str,
) -> None:
    """The swap's transaction may go through after the command ended: the swap finishes first."""
    real_swap_in = restore_swap.swap_in

    def swap_in(*a: object, **k: object) -> Any:
        signal.getsignal(sig)(sig, None)  # while the transaction runs
        return real_swap_in(*a, **k)

    monkeypatch.setattr(restore_swap, "swap_in", swap_in)

    result, text = _restore(install)

    _went_back(install, result, text)
    assert said in text


def test_going_back_is_not_cut_short_by_a_stop_and_sets_them_back(
    install: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A second Ctrl+C stopped going back half way, with the backup's databases still in place."""
    signals = (signal.SIGINT, *STOPS)
    before = {sig: signal.getsignal(sig) for sig in signals}
    seen: dict[int, object] = {}
    calls = SimpleNamespace(stops=0, file=None)

    def stop(*_a: object, **_k: object) -> int:
        calls.stops += 1
        if calls.stops > 1:  # going back's
            seen.update({sig: signal.getsignal(sig) for sig in signals})
            calls.file = restore.console.file
        return 0

    monkeypatch.setattr(restore, "compose_stop", stop)
    monkeypatch.setattr(restore, "_sync_env", _raise(OSError(errno.EIO, "Input/output error")))

    result, text = _restore(install)

    _went_back(install, result, text)
    assert all(seen[sig] is signal.SIG_IGN for sig in signals), seen
    assert type(calls.file).__name__ == "_QuietOnFailure", "output that fails does not stop it"
    assert {sig: signal.getsignal(sig) for sig in signals} == before, "set back once the restore ended"
    assert type(restore.console.file).__name__ != "_QuietOnFailure"


def test_a_signal_ignored_before_the_restore_stays_ignored(
    install: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`nohup faden restore -y &`, then a logout: the restore goes on, as before."""
    sig = signal.SIGTERM
    seen: list[object] = []
    monkeypatch.setattr(restore, "_sync_env", lambda _ctx: seen.append(signal.getsignal(sig)))
    previous = signal.signal(sig, signal.SIG_IGN)
    try:
        result, _text = _restore(install)
        after = signal.getsignal(sig)
    finally:
        signal.signal(sig, previous)

    assert result.exit_code == 0, result.output
    assert seen == [signal.SIG_IGN] and after is signal.SIG_IGN


def _opened(install: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, *, encrypted: bool) -> Path:
    """The backup's decrypted copy, in the install's folder for one; a copy restored as it is, else."""
    held = install.root / backup_crypto.RESTORE_OPENED
    opened = held / "backup" if encrypted else install.source / ".opened"

    def open_it(*_a: object) -> Path:
        opened.mkdir(parents=True)
        (opened / ".env.bak").write_bytes((install.source / ".env.bak").read_bytes())
        return opened

    if encrypted:
        monkeypatch.setattr(backup_crypto, "is_encrypted", lambda path: path == install.source)
        monkeypatch.setattr(backup_crypto, "read_index", lambda path: {})
        config = SimpleNamespace(profiles=[], install_dir=str(install.root), install_path=install.root)
        monkeypatch.setattr(restore, "load_config", lambda: config)
        monkeypatch.setattr(restore, "_open", open_it)
    else:
        open_it()
    return opened


def test_a_restore_removes_the_decrypted_copy_once_the_backups_files_are_in(
    install: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Before the old databases are dropped, while a kill is no longer a stop."""
    opened = _opened(install, monkeypatch, encrypted=True)
    seen: list[bool] = []

    def drop_old(*_a: object) -> list[str]:
        seen.append(opened.exists())
        return []

    monkeypatch.setattr(restore_swap, "drop_old", drop_old)

    result, text = _restore(install)

    assert result.exit_code == 0, result.output
    assert "Restore complete." in text
    assert seen == [False]
    assert not opened.parent.exists()


@pytest.mark.parametrize("encrypted", [True, False], ids=["encrypted", "a-leftover-copy-restored-as-it-is"])
def test_going_back_removes_the_decrypted_copy_of_an_encrypted_backup_first(
    install: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, *, encrypted: bool,
) -> None:
    """Going back can take minutes, and a kill -9 cannot be caught: the copy goes first."""
    opened = _opened(install, monkeypatch, encrypted=encrypted)
    held = install.root / backup_crypto.RESTORE_OPENED
    seen: list[bool] = []
    calls = SimpleNamespace(stops=0)

    def stop(*_a: object, **_k: object) -> int:
        calls.stops += 1
        if calls.stops > 1:  # going back's
            seen.append(opened.exists())
        return 0

    monkeypatch.setattr(restore, "compose_stop", stop)
    monkeypatch.setattr(restore, "_sync_env", _raise(OSError(errno.EIO, "Input/output error")))

    result = CliRunner().invoke(restore.restore_cmd, [str(install.source if encrypted else opened), "-y"])

    _went_back(install, result, " ".join(result.output.split()))
    assert seen == [not encrypted], "an encrypted backup's copy goes before going back stops the services"
    assert not held.exists()


def test_postgres_password_is_written_from_the_env_that_went_back_when_a_volume_did_not(
    install: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`faden up`, which the message names, does not write it: the services could not log in."""
    real_put_back = restore.put_back
    synced: list[dict[str, str]] = []

    def put_back(kept: backup.Kept, ctx: ComposeContext) -> list[str]:
        return [*real_put_back(kept, ctx), "the volume faden_data: still the backup's"]

    def sync_postgres_password(ctx: ComposeContext, env_path: Path) -> None:
        synced.append(read_env_file(env_path))

    monkeypatch.setattr(restore, "put_back", put_back)
    monkeypatch.setattr(restore, "_sync_postgres_password", sync_postgres_password)
    monkeypatch.setattr(restore, "_sync_env", _raise(OSError(errno.EIO, "Input/output error")))

    result, text = _restore(install)

    assert result.exit_code == 1, result.output
    assert synced[-1] == LIVE, "from the .env before the restore"
    assert "was not started" in text


def test_key_files_keep_the_keys_from_before_when_the_env_did_not_go_back(
    install: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The next compose command wrote the backup's keys from .env into the key files that had gone back."""
    def put_back(kept: backup.Kept, ctx: ComposeContext) -> list[str]:
        secret_files.put_back(Path(str(ctx.project_dir)), kept.key_files)
        return [".env: could not be written"]

    monkeypatch.setattr(restore, "put_back", put_back)
    monkeypatch.setattr(restore, "_sync_env", _raise(OSError(errno.EIO, "Input/output error")))

    result, text = _restore(install)

    assert result.exit_code == 1, result.output
    assert _key_file(install, MASTER) == "master-key-now", "not the backup's again"
    assert "starting the database server: the keys' files could not be written" in text
    assert "was not started" in text

def test_an_install_whose_files_did_not_go_back_is_not_started(
    install: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Started, its services would hold the backup's keys against the data from before the restore."""
    monkeypatch.setattr(restore, "put_back", _raise(OSError(errno.ENOSPC, "No space left on device")))
    monkeypatch.setattr(restore, "_sync_env", _raise(OSError(errno.EIO, "Input/output error")))

    result, text = _restore(install)

    assert result.exit_code == 1, result.output
    assert install.steps[-1] == "swap_back" and "drop_old" not in install.steps, "the databases went back"
    assert f"what the restore replaced: [Errno {errno.ENOSPC}] No space left on device" in text
    assert "was not started" in text and "`faden up`" in text
    assert "What the restore replaced is kept in" in text
    assert "is running again" not in text


def test_put_back_keeps_what_did_not_go_back_when_the_volumes_fail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An error of the volumes' step dropped the lines before it, such as an .env that did not go back."""
    env_path = tmp_path / "install" / ".env"
    env_path.mkdir(parents=True)  # a folder where the .env goes back: that write fails
    kept = backup.Kept(work_dir=tmp_path / "kept", env_path=env_path, env=b"A=1\n", volumes=["faden_data"])
    monkeypatch.setattr(backup, "restore_volumes", _raise(RuntimeError("docker is not running")))
    ctx = ComposeContext(compose_files=[], env_file=tmp_path / "missing.env", project_dir=None)

    lines = backup.put_back(kept, ctx)

    assert lines[0].startswith(".env: "), lines
    assert any("the volumes: docker is not running" in line for line in lines), lines
