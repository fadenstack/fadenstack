"""``faden restore`` — restore from a backup directory.

Examples:
    faden restore backups/20250115T120000Z
    faden restore backups/20250115T120000Z --verify-only
    faden restore backups/20250115T120000Z --db-only
    faden restore backups/20250115T120000Z --skip-env
    faden restore backups/20250115T120000Z --key-file /media/usb/fadenstack-recovery-key.txt

Each database becomes exactly the backup's. While the install keeps running, every database of the backup is
restored beside the live one (``<db>__restore``); a pg_restore error stops the restore there, with the live
databases untouched (core/restore_swap.py). Then, behind the maintenance page, the services stop, one
transaction swaps the names (live → ``<db>__old``, restored → live), the backup's ``.env``, volumes and
certificate material go in -- what they replace kept first -- and everything starts again. Healthy: the old
databases are dropped, "Restore complete". Not healthy, or any step after the swap fails or is stopped
(Ctrl+C or another signal a process can catch, ``_Stops``): everything goes back as it was, and the restore
exits 1.
"""

from __future__ import annotations

import os
import shutil
import signal
import sys
import threading
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import IO, Any

import click
from rich.markup import escape

from faden_cli.core import backup_crypto, key_check, maintenance, restore_swap, secret_files
from faden_cli.core.key_record import KeyRecordError
from faden_cli.core.backup import (
    EnvSnapshot,
    FilesNotKept,
    Kept,
    Prepared,
    RestoreResult,
    SnapshotChangedError,
    describe_release,
    keep_before_restore,
    prepare_restore,
    put_back,
    read_env_snapshot,
    read_manifest,
    restore_env,
    restore_log_path,
    restore_stamp,
    restore_tls,
    restore_volumes,
    verify_backup,
)
from faden_cli.core.backup import data_dir_of
from faden_cli.core.compose import (
    HEALTHY_WITHIN,
    ComposeContext,
    build_context_from_config,
    ps as compose_ps,
    restart as compose_restart,
    service_names,
    stop as compose_stop,
    up as compose_up,
)
from faden_cli.core.console import console, error, info, success, warning
from faden_cli.core.private_files import open_private
from faden_cli.core.settings import FadenConfig, load_config
from faden_cli.commands.deploy import _regenerate_rmq_definitions, _sync_postgres_password


@click.command("restore")
@click.argument("backup_dir", type=click.Path(exists=True, file_okay=False))
@click.option("--db-only", is_flag=True, default=False, help="Restore databases only.")
@click.option("--skip-env", is_flag=True, default=False, help="Don't overwrite the current .env.")
@click.option(
    "--verify-only",
    is_flag=True,
    default=False,
    help="Validate checksums without restoring.",
)
@click.option(
    "--key-file",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    default=None,
    help="The recovery key, for an encrypted backup; otherwise it is asked for.",
)
@click.option("-y", "--yes", is_flag=True, default=False, help="Skip confirmation prompt.")
def restore_cmd(
    backup_dir: str,
    *,
    db_only: bool,
    skip_env: bool,
    verify_only: bool,
    key_file: Path | None,
    yes: bool,
) -> None:
    """Restore Fadenstack from a backup directory.

    BACKUP_DIR is the path to a timestamped backup folder containing
    a manifest.json file created by ``faden backup``. An encrypted backup
    is opened with the recovery key first.
    """
    console.print("\n[bold magenta]fadenstack — Restore[/bold magenta]\n")

    backup_path = Path(backup_dir).resolve()
    if not backup_crypto.is_encrypted(backup_path):
        _restore_cmd(backup_path, backup_path, db_only=db_only, skip_env=skip_env, verify_only=verify_only, yes=yes)
        return
    # An encrypted backup names its release in the clear (its index): a newer one is refused before the key is
    # asked for.
    _refuse_newer(backup_crypto.read_index(backup_path) or {})
    cfg = load_config()
    if not cfg.install_dir:
        error(
            "Opening an encrypted backup takes the install folder that faden.yaml names (install_dir), and "
            "none is set: `faden deploy` sets it. Nothing was changed."
        )
        sys.exit(1)
    folder = _claim_room(backup_path, cfg.install_path)
    # A closed terminal or a kill removes the decrypted copy before the process ends (a Ctrl+C reaches finally).
    with backup_crypto.closed_on_signals(folder):
        try:
            opened = _open(backup_path, key_file, folder)
            _restore_cmd(
                backup_path, opened, db_only=db_only, skip_env=skip_env, verify_only=verify_only, yes=yes,
                opened_in=folder,
            )
        finally:
            if not backup_crypto.close_opened(folder):
                warning(f"The decrypted backup could not be removed: {folder}. Remove it.")


def _claim_room(backup_path: Path, install: Path) -> Path:
    """The owner-only folder in *install* the encrypted backup is opened in, on the server's own disk.

    Before the recovery key is asked for, and before anything is written: the restore stops when the disk has
    less room than the backup takes, or when another restore holds the folder. It never opens the backup on
    its own medium.
    """
    need, free = backup_crypto.open_need(backup_path), shutil.disk_usage(install).free
    if free < need:
        error(
            f"Opening the encrypted backup takes {restore_swap.human(need)} in {install}; "
            f"{restore_swap.human(free)} is free there. Make room, then run the restore again. "
            "Nothing was changed."
        )
        sys.exit(1)
    try:
        return backup_crypto.claim_opened(install)
    except (backup_crypto.OpenError, OSError) as exc:
        error(f"{exc} Nothing was changed.")
        sys.exit(1)


def _open(backup_path: Path, key_file: Path | None, folder: Path) -> Path:
    """Decrypt the backup into *folder*, with the recovery key from --key-file, the server, or asked for."""
    from faden_cli.commands.backup import with_recovery_key  # noqa: PLC0415

    def open_it(key: backup_crypto.RecoveryKey) -> Path:
        info("Opening the backup…")
        opened = backup_crypto.open_backup(backup_path, key, folder)
        left = backup_path / backup_crypto.OPENED  # an older release's copy, which open_backup removes
        if left.exists() or left.is_symlink():
            warning(f"A decrypted copy an older release left in the backup could not be removed: {left}. "
                    "Remove it.")
        return opened

    cfg = load_config()
    return with_recovery_key(backup_path, key_file, cfg.install_path if cfg.install_dir else None, open_it)


def _refuse_newer(manifest: dict) -> None:
    """Refuse a backup of a release newer than this CLI, before anything is checked or changed.

    Its ``.env`` names the newer release's images and holds what the newer release wrote; this CLI's restore,
    its compose calls and its ``.env`` writers do not know them. The manifest's ``release`` is the install's
    ``VERSION`` when the backup was taken (``faden_version``, the CLI that took it, is not: an upgrade's
    backup is taken by the newer CLI and holds the release before). A manifest without ``release`` (a
    backup from before 0.7.0, or of a source checkout) passes.
    """
    from faden_cli import __version__  # noqa: PLC0415
    from faden_cli.core.release_feed import cli_install_command, is_newer  # noqa: PLC0415
    from faden_cli.core.update_check import installer  # noqa: PLC0415

    release = str(manifest.get("release") or "").strip()
    # A release that is not a version (a hand-set VERSION) is not refused on a guess: is_newer says False.
    if not release or not is_newer(release, __version__):
        return
    error(
        f"This backup is of release {release}, newer than this faden ({__version__}): nothing was changed.\n"
        "  Restore it with the faden of that release (or newer):\n"
        f"    {cli_install_command(installer(), release, latest=False)}\n"
        "  Going back to an older release is restoring a backup taken BEFORE the upgrade, with the older faden\n"
        "  (Help: Upgrading, Going back)."
    )
    sys.exit(1)


def _restore_cmd(
    backup_path: Path, source: Path, *, db_only: bool, skip_env: bool, verify_only: bool, yes: bool,
    opened_in: Path | None = None,
) -> None:
    """Check the backup in *source* (the backup, or its decrypted copy in *opened_in*) and restore it."""
    manifest = read_manifest(source)
    if manifest is None:
        error(f"No manifest.json found in {source}")
        sys.exit(1)

    # ── Show backup info ──────────────────────────────────────
    console.print(f"  Backup date:    {manifest.get('created_at', 'unknown')}")
    console.print(f"  Release:        {describe_release(manifest)}")
    _refuse_newer(manifest)
    db_names = list(manifest.get("databases", {}).keys())
    console.print(f"  Databases:      {', '.join(db_names)}")
    if manifest.get("env_snapshot"):
        console.print(f"  .env snapshot:  {manifest['env_snapshot']}")
    if manifest.get("volumes"):
        console.print(f"  Volumes:        {', '.join(manifest['volumes'])}")
    console.print()

    # ── Verify checksums ──────────────────────────────────────
    info("Verifying backup checksums…")
    check_errors = verify_backup(source, manifest)
    if check_errors:
        for msg in check_errors:
            error(f"  {msg}")
        sys.exit(1)
    success("Checksums OK.")

    if verify_only:
        return

    cfg = load_config()
    # Read once: the key checks before and after the swap and the .env and record put in are these bytes.
    env_taken: EnvSnapshot | None = None
    if not db_only and not skip_env:
        try:
            env_taken = read_env_snapshot(source, manifest)
            _refuse_lost_keys(env_taken.env if env_taken is not None else None, cfg)
        except (SnapshotChangedError, OSError, UnicodeDecodeError) as exc:
            error(f"The backup's .env snapshot could not be read as checked: {escape(str(exc))}. "
                  "Nothing was changed.")
            sys.exit(1)

    # ── Confirm ───────────────────────────────────────────────
    if not yes:
        console.print()
        warning("This replaces every database the backup holds with the backup's, exactly.")
        click.confirm("Proceed with restore?", default=False, abort=True)

    ctx = build_context_from_config(cfg)
    install = Path(str(ctx.project_dir)) if ctx.project_dir else Path.cwd()
    stamp = restore_stamp()
    log_path = restore_log_path(install, stamp)
    info(f"pg_restore's whole output goes to {log_path}")

    # ── 1. Beside the running install: nothing it runs on changes ──
    console.print("\n[bold cyan]Restoring the databases beside the live ones…[/bold cyan]")
    compose_up(ctx, services=["postgres"], detach=True, wait=True, timeout=60)
    with open_private(log_path) as log:
        try:
            prepared = prepare_restore(ctx, source, manifest, log, db_only=db_only, work_parent=install)
        except restore_swap.RestoreRefused as exc:
            error(str(exc))
            sys.exit(1)
        except (restore_swap.RestoreFailed, restore_swap.PostgresError) as exc:
            error(f"The restore failed: {exc}.")
            error(f"  Nothing was changed: the live databases and the services are as they were. "
                  f"pg_restore's whole output: {log_path}")
            sys.exit(1)
    success(f"Restored beside the live databases: {', '.join(prepared.names)}.")
    if prepared.not_in_backup:
        info(f"Not in the backup, left as they are: {', '.join(prepared.not_in_backup)}.")

    # ── 2. Swap in, behind the maintenance page ───────────────
    # The front door stays up and tells users the platform is being worked on, instead of refusing connections
    # until the end. Lifted however this ends. nginx holds none of the volumes a restore writes.
    with maintenance.during(install, reason="restore"):
        outcome = _swap_in(ctx, cfg, source, manifest, prepared, install / f".restore-{stamp}",
                           db_only=db_only, skip_env=skip_env, opened_in=opened_in, env_taken=env_taken)

    console.print()
    if not outcome.ok:
        for line in outcome.messages:
            error(line)
        error(f"  pg_restore's whole output: {log_path}")
        sys.exit(1)
    # The install runs the release whose .env the restore put back: the marker names that release again.
    marked = _mark_release(install, ctx.env_file, manifest, env_restored=outcome.result.env_restored)
    from faden_cli.core.backend_tool import record_event  # noqa: PLC0415

    result = outcome.result
    record_event(
        "backup.restore", "install", Path(str(backup_path)).name,
        metadata={
            "databases": list(result.databases_restored or []), "db_only": db_only,
            "encrypted": source != backup_path,
        },
    )
    if outcome.left:
        error("The backup is restored and every service is healthy, but these old databases could not be dropped:")
        for line in outcome.left:
            error(f"  {line}")
        error(f"  Drop them with: docker exec {restore_swap.container()} psql -U postgres "
              + " ".join(f'-c "DROP DATABASE IF EXISTS {restore_swap.quote(name.split(" ", 1)[0])};"'
                         for name in outcome.left))
        sys.exit(1)
    success("Restore complete.")
    console.print(f"  Databases: {', '.join(result.databases_restored)} (exactly the backup's; the ones before dropped)")
    if result.env_restored:
        console.print(
            "  .env: restored"
            + (", with its key record" if manifest.get("key_record") else "")
            + (f" (release {marked})" if marked else "")
        )
    for line in outcome.unchecked:
        warning(f"  {line}")
    if result.volumes_restored:
        console.print(f"  Volumes: {', '.join(result.volumes_restored)}")
    if result.tls_restored:
        console.print(f"  Certificate material: {len(result.tls_restored)} file(s); the machines still trust it")
    _still_to_do(marked)
    console.print(f"  Log: {log_path}")


def _refuse_lost_keys(env_taken: bytes | None, cfg: FadenConfig) -> None:
    """Stop before anything changes when the backup's ``.env`` lacks a key that seals the backup's data.

    A gate token the gates would not start with seals nothing: restore_env puts a new one in with ``.env``,
    after the swap. Tried here first on the backup's bytes: the renewed ``.env`` reads as the backup's, with
    only the gate tokens new and each one usable, or the restore stops while nothing has changed yet. So it
    does for a renewal in a file with line breaks other than line feeds, which compose's own .env reader
    does not take as line ends: there the new token could land inside another value.

    *env_taken* is the backup's ``.env.bak`` as the restore read it (``read_env_snapshot``); ``None``: none.
    """
    from faden_cli.core import key_record  # noqa: PLC0415
    from faden_cli.core.env_gen import (  # noqa: PLC0415
        lost_data_keys,
        renew_gate_tokens,
        usable_gate_token,
    )
    from faden_cli.core.secret_files import unusable_tokens  # noqa: PLC0415

    if env_taken is None:
        return
    lost = lost_data_keys(key_record.parse_env(env_taken), profiles=list(cfg.profiles))
    if lost:
        error(
            f"The backup's .env has no value for {', '.join(lost)}.\n"
            "  Data in the backup is sealed with it and opens with no other value. Nothing was changed.\n"
            "  If this server's own .env holds the key, restore with --skip-env, which keeps that file."
        )
        sys.exit(1)
    taken = env_taken
    data, renewed = renew_gate_tokens(taken)
    before, after = key_record.parse_env(taken), key_record.parse_env(data)
    others = [key for key in before.keys() | after.keys() if before.get(key) != after.get(key)]
    others = [key for key in others if key not in renewed]
    text = taken.decode("utf-8", errors="replace").replace("\r\n", "\n")
    other_breaks = len(text.splitlines()) != len(text.split("\n")) - text.endswith("\n")
    renewed_usable = all(usable_gate_token(after.get(key, "")) for key in renewed)
    if (renewed and other_breaks) or others or not renewed_usable or unusable_tokens(after):
        error(
            "The backup's .env does not read the same with new gate tokens in it: its lines are not as faden "
            "writes them. Nothing was changed.\n"
            "  Put its gate token lines right by hand, or restore with --skip-env, which keeps this server's "
            ".env."
        )
        sys.exit(1)


#: The front door, which keeps running (and serving the maintenance page), and the database server, which
#: renames its databases: neither is stopped for the swap.
_FRONT = "nginx"
_POSTGRES = "postgres"
#: How long the services may take to become healthy after the swap, as for an upgrade.
_HEALTHY_WITHIN = HEALTHY_WITHIN


@dataclass
class Outcome:
    """How phase 2 ended: *ok* when the restored install is healthy; *left* the old databases that would not drop;
    *messages* what to tell the operator when it is not ok."""

    ok: bool
    result: RestoreResult = field(default_factory=RestoreResult)
    left: list[str] = field(default_factory=list)
    messages: list[str] = field(default_factory=list)
    #: What the key check could not cover (an older image without it), said after "Restore complete".
    unchecked: list[str] = field(default_factory=list)


def _stop_services(ctx: ComposeContext, names: list[str]) -> int:
    """Stop everything but nginx and Postgres; the containers keep their volumes and networks."""
    running = [name for name in names if name not in (_FRONT, _POSTGRES)]
    return compose_stop(ctx, services=running) if running else 0


def _not_healthy(ctx: ComposeContext) -> list[str]:
    """The services that are not running and healthy (one-off migrators that ended with 0 aside)."""
    found: list[str] = []
    for row in compose_ps(ctx):
        state, health = (row.state or row.status or "").lower(), (row.health or "").lower()
        if state == "exited" and row.exit_code == 0:
            continue
        if state != "running" or health in ("unhealthy", "starting"):
            found.append(f"{row.service or row.name} ({health or state})")
    return found


def _after_env(ctx: ComposeContext, cfg: FadenConfig, env_path: Path) -> None:
    """What follows a new .env: Postgres' password and RabbitMQ's users written from it (both read .env)."""
    from faden_cli.core.env_gen import read_env_file  # noqa: PLC0415

    info("Syncing Postgres password with the .env…")
    _sync_postgres_password(ctx, env_path)
    # RabbitMQ makes its users from definitions.json on every start; the services log in with the passwords in
    # .env. The file still held those of the .env the restore replaced: RabbitMQ refused the backend and the
    # gateway (ACCESS_REFUSED), and the install did not come back. `faden upgrade` writes it the same way.
    _regenerate_rmq_definitions(Path(str(ctx.project_dir)), read_env_file(env_path), cfg.profiles)


def _swap_in(
    ctx: ComposeContext,
    cfg: FadenConfig,
    source: Path,
    manifest: dict,
    prepared: Prepared,
    work_dir: Path,
    *,
    db_only: bool,
    skip_env: bool,
    opened_in: Path | None = None,
    env_taken: EnvSnapshot | None = None,
) -> Outcome:
    """Phase 2: stop, swap, put the backup's files in, start; healthy: drop the old databases; else go back.

    *opened_in* holds *source* when it is an encrypted backup's decrypted copy (backup_crypto.claim_opened).
    *env_taken* is its ``.env.bak`` and key record as read before anything stopped (``read_env_snapshot``).
    """
    console.print("\n[bold cyan]Stopping application services…[/bold cyan]")
    names = service_names(ctx)
    copies = [name + restore_swap.RESTORE_SUFFIX for name in prepared.names]
    if _stop_services(ctx, names) != 0:
        left = restore_swap.drop(copies)
        started = compose_up(ctx, detach=True, wait=True, timeout=_HEALTHY_WITHIN)
        return Outcome(False, messages=[
            "The services could not be stopped, so nothing was swapped: the live databases are as they were.",
            *([f"  These copies could not be dropped: {'; '.join(left)}"] if left else []),
            "  The services were started again" + ("." if started == 0 else f", not all of them (exit {started})."),
        ])
    compose_up(ctx, services=[_POSTGRES], detach=True, wait=True, timeout=60)

    console.print("\n[bold cyan]Swapping the restored databases in…[/bold cyan]")
    result = RestoreResult(databases_restored=list(prepared.names))
    held = _Held()
    # From the swap to the drop of the old databases, every way out goes back: a step's error, a step that
    # ends the process (sys.exit), Ctrl+C and the other stops (_Stops). A key file that cannot be written, on
    # a full disk for one, raises here instead of ending the process (ComposeContext.raise_key_file_errors).
    with _Stops() as stops:
        try:
            swapped = restore_swap.swap_in(prepared.names, prepared.live)
        except restore_swap.SwapFailed as exc:
            stops.release()
            left = restore_swap.drop(copies)
            started = compose_up(ctx, detach=True, wait=True, timeout=_HEALTHY_WITHIN)
            return Outcome(False, messages=[
                (f"The databases could not be swapped ({exc}); nothing was renamed, the live databases are "
                 "as they were."),
                *([f"  These copies could not be dropped: {'; '.join(left)}"] if left else []),
                "  The services were started again"
                + ("." if started == 0 else f", not all of them (exit {started})."),
            ])
        ctx.raise_key_file_errors = True
        try:
            stops.arm()
            success(f"Swapped in: {', '.join(prepared.names)} "
                    f"(the ones before kept as <name>{restore_swap.OLD_SUFFIX}).")
            unchecked = _put_in(ctx, cfg, source, manifest, prepared, work_dir=work_dir, names=names,
                                result=result, held=held, db_only=db_only, skip_env=skip_env,
                                env_taken=env_taken)
            _close_opened(opened_in)  # the backup's files are in: its decrypted copy goes
            stops.hold()  # through the drop of the old databases
        except BaseException as exc:  # going back is the one way out until drop_old (see above)
            stops.hold()
            _close_opened(opened_in)
            return _go_back(ctx, cfg, names, swapped=swapped, kept=held.kept, result=result,
                            why=_why_back(exc))
        finally:
            ctx.raise_key_file_errors = False
        left = restore_swap.drop_old(swapped)
    if held.kept is not None:
        held.kept.discard()
    ctx.kept_key_files = {}
    return Outcome(True, result=result, left=left, unchecked=unchecked)


class _GoBack(Exception):  # noqa: N818 -- says what follows it, like FilesNotKept
    """A step after the swap failed in a way it can name: the restore goes back, saying *why*."""

    def __init__(self, why: str) -> None:
        super().__init__(why)
        self.why = why


#: What stops a restore from outside besides Ctrl+C: a plain kill and a closed terminal (backup_crypto), and
#: Ctrl+\ (SIGQUIT) or Ctrl+Break (SIGBREAK, Windows). A closed console window and Stop-Process on Windows,
#: ``kill -9`` and a power cut cannot be caught.
_STOPS: tuple[int, ...] = backup_crypto.STOPPING_SIGNALS
_STOPPED_BY = {
    "SIGHUP": "a closed terminal", "SIGTERM": "a kill", "SIGQUIT": "Ctrl+\\", "SIGBREAK": "Ctrl+Break",
}


class _Ended(BaseException):
    """A stop other than Ctrl+C (:data:`_STOPS`) between the swap and the drop of the old databases."""

    def __init__(self, signum: int) -> None:
        super().__init__(signal.Signals(signum).name)
        self.signum = signum


class _QuietOnFailure:
    """The console's file while going back: a write that fails is dropped, its descriptor points at nothing.

    A closed terminal or pipe (``faden restore | tee log``, then Ctrl+C) then stops neither this process (rich
    ends a write to a closed pipe with SystemExit) nor the compose commands it starts, which write to the same
    descriptor. A file that takes the writes (``> log``, ``nohup``) keeps them.
    """

    def __init__(self, file: IO[str]) -> None:
        self._file = file

    def write(self, text: str) -> int:
        try:
            return self._file.write(text)
        except (OSError, ValueError):
            self._silence()
            return len(text)

    def flush(self) -> None:
        try:
            self._file.flush()
        except (OSError, ValueError):
            self._silence()

    def _silence(self) -> None:
        with suppress(OSError, ValueError):
            fd = self._file.fileno()
            # `2>&1 | tee`: the compose commands' errors go to the same closed pipe.
            targets = [fd, 2] if fd == 1 and os.path.sameopenfile(1, 2) else [fd]
            devnull = os.open(os.devnull, os.O_WRONLY)
            try:
                for target in targets:
                    os.dup2(devnull, target)
            finally:
                os.close(devnull)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._file, name)


class _Stops:
    """Ctrl+C and the other stops (:data:`_STOPS`) from the swap until the restore ends or goes back.

    Their default ended the process at once, with the backup's databases and ``.env`` in place and the
    services stopped. During the swap a stop waits, as the swap's transaction may still go through. After it
    (:meth:`arm`) a stop goes back as an error does, and one that came during the swap does so then. Going
    back and the drop of the old databases are not cut short (:meth:`hold`); the restore ends right after. A
    signal ignored before (``nohup``) stays ignored. Outside the main thread no handler can be set; stops are
    as they were there.
    """

    def __init__(self) -> None:
        self.mode = "wait"
        self.got: int | None = None
        self.previous: dict[int, Any] = {}
        self.file: tuple[Any] | None = None

    def __enter__(self) -> _Stops:
        if threading.current_thread() is threading.main_thread():
            for sig in (signal.SIGINT, *_STOPS):
                before = signal.getsignal(sig)
                if before is not signal.SIG_IGN:
                    self.previous[sig] = signal.SIG_DFL if before is None else before
                    signal.signal(sig, self._stop)
        return self

    def __exit__(self, *_exc: object) -> None:
        self.release()

    def _stop(self, signum: int, _frame: object) -> None:
        if self.mode == "wait":
            self.got = self.got or signum
        elif self.mode == "armed":
            if signum == signal.SIGINT:
                raise KeyboardInterrupt
            raise _Ended(signum)

    def arm(self) -> None:
        """After the swap: a stop goes back, and one that came during the swap does so now."""
        self.mode = "armed"
        got, self.got = self.got, None
        if got == signal.SIGINT:
            raise KeyboardInterrupt
        if got is not None:
            raise _Ended(got)

    def hold(self) -> None:
        """Going back, or the drop of the old databases: no stop and no output that fails cuts it short.

        The signals are ignored, also by the compose commands started from here that do not catch them, and
        the console writes through :class:`_QuietOnFailure`.
        """
        self.mode = "held"
        for sig in self.previous:
            signal.signal(sig, signal.SIG_IGN)
        if self.file is None:
            self.file = (getattr(console, "_file", None),)  # None: rich's own choice of file
            console.file = _QuietOnFailure(console.file)

    def release(self) -> None:
        """The signals and the console's file as they were (also on leaving the ``with``)."""
        for sig, handler in self.previous.items():
            signal.signal(sig, handler)
        self.previous = {}
        if self.file is not None:
            console.file = self.file[0]
            self.file = None


def _close_opened(opened_in: Path | None) -> None:
    """An encrypted backup's decrypted copy goes once nothing reads it: its files are in, or it goes back.

    Going back can take minutes, and a ``kill -9`` cannot be caught: the copy goes first, not at the end of
    the restore (``backup_crypto.close_opened``). The restore keeps the lock until it ends. A backup restored
    as it is (*opened_in* is None) stays.
    """
    if opened_in is not None:
        with suppress(Exception):
            backup_crypto.close_opened(opened_in, unlock=False)


@dataclass
class _Held:
    """What :func:`_put_in` kept before it replaced anything, for going back however it ends."""

    kept: Kept | None = None


def _put_in(
    ctx: ComposeContext,
    cfg: FadenConfig,
    source: Path,
    manifest: dict,
    prepared: Prepared,
    *,
    work_dir: Path,
    names: list[str],
    result: RestoreResult,
    held: _Held,
    db_only: bool,
    skip_env: bool,
    env_taken: EnvSnapshot | None = None,
) -> list[str]:
    """After the swap: keep, put the backup's files in, start, check the keys; returns what the check left.

    Every failure raises, :class:`_GoBack` when it can say why; :func:`_swap_in` goes back.
    """
    try:
        held.kept = keep_before_restore(ctx, manifest, work_dir, db_only=db_only, skip_env=skip_env,
                                        volumes=prepared.volumes)
    except BaseException as exc:
        shutil.rmtree(work_dir, ignore_errors=True)  # partial copies; nothing of the install was replaced yet
        if isinstance(exc, (FilesNotKept, OSError)):
            raise _GoBack(f"What the restore replaces could not be kept: {exc}") from exc
        raise
    kept = held.kept
    # Kept, the key files may take the backup's keys from here on; going back puts them back (core/secret_files.py).
    ctx.kept_key_files = {
        name: data.decode("utf-8", errors="replace") for name, data in kept.key_files.items() if data is not None
    }
    _put_files(ctx, source, manifest, kept, result, db_only=db_only, env_taken=env_taken)
    _after_files(ctx, cfg, env_taken, kept, result)

    console.print("\n[bold cyan]Starting all services…[/bold cyan]")
    started = compose_up(ctx, detach=True, wait=True, timeout=_HEALTHY_WITHIN)
    if started != 0:
        sick = _not_healthy(ctx)
        why = f"The restored install did not become healthy (docker compose up exited with {started})"
        raise _GoBack(why + (f": {', '.join(sick)}" if sick else ""))
    # nginx read the certificate and picked plain HTTP or HTTPS when it started; a restored one is only served
    # after it starts again.
    if result.tls_restored and _FRONT in names:
        compose_restart(ctx, services=[_FRONT])
    # The keys the services now hold must open the data restored with them, before the databases this restore
    # replaced are dropped: after that there is no going back. Passed, the key record is written from the
    # restored .env (core/key_check.py, key_record.py).
    console.print("\n[bold cyan]Checking the keys against the restored data…[/bold cyan]")
    checked = (
        key_check.check_and_record(Path(str(ctx.env_file)), list(cfg.profiles)) if ctx.env_file else None
    )
    if checked is not None and not checked.ok:
        raise _GoBack(
            "The keys in the restored .env do not open the restored data: " + "; ".join(checked.lines())
        )
    if checked is not None and checked.complete:
        success("The keys open the restored data; the key record is written from the restored .env.")
    _sync_env(ctx)
    return checked.lines() if checked is not None else []


def _put_files(
    ctx: ComposeContext, source: Path, manifest: dict, kept: Kept, result: RestoreResult, *, db_only: bool,
    env_taken: EnvSnapshot | None = None,
) -> None:
    """The backup's files: .env (with its key record), the volumes, the certificate material.

    The ``.env`` and record put in are *env_taken*, the backup's as read before anything stopped.
    :class:`_GoBack` names the ones that did not go in.
    """
    if kept.env_path is not None:
        console.print("\n[bold cyan]Restoring .env…[/bold cyan]")
        record = str(manifest.get("key_record") or "")
        if env_taken is None:
            warning("  No .env snapshot in backup.")
        else:
            result.env_restored = restore_env(source, kept.env_path, key_record_file=record, taken=env_taken)
    failed: list[str] = []
    if not db_only and manifest.get("volumes"):
        console.print("\n[bold cyan]Restoring Docker volumes…[/bold cyan]")
        result.volumes_restored = restore_volumes(source, manifest, data_dir=data_dir_of(ctx.env_file), ctx=ctx,
                                                  failed=failed)
    if not db_only and manifest.get("tls_material") and ctx.project_dir:
        console.print("\n[bold cyan]Restoring the certificate material…[/bold cyan]")
        result.tls_restored = restore_tls(source, Path(str(ctx.project_dir)), list(manifest["tls_material"]))
    if kept.env_path is not None and not result.env_restored:
        failed.append(".env")
    if failed:
        raise _GoBack(f"Not restored: {', '.join(failed)}")


def _after_files(
    ctx: ComposeContext, cfg: FadenConfig, env_taken: EnvSnapshot | None, kept: Kept, result: RestoreResult,
) -> None:
    """What the restored files need before the services start.

    The keys a release now requires, Postgres' password and RabbitMQ's users, the provenance signer. A key
    the key record lists that a writer here would create or replace is refused (core/key_record.py), and
    raises :class:`_GoBack`, as any failure after the swap goes back.
    """
    taken = env_taken.env if env_taken is not None else None
    try:
        if result.env_restored:
            env_path = kept.env_path or Path(str(ctx.env_file))
            # A .env backed up before a release required it may lack a key the compose file now requires. One
            # that seals stored data is there: _refuse_lost_keys looked before anything stopped.
            from faden_cli.core.env_gen import fill_required_env  # noqa: PLC0415

            for note in fill_required_env(env_path, profiles=list(cfg.profiles)):
                warning(note)
            # Before _after_env: its first compose command writes the keys' files, and a restore keeps their old
            # values to put back, so a value made up just now would replace a file's without a word.
            if ctx.project_dir:
                _refuse_made_up_keys(Path(str(ctx.project_dir)), env_path, taken)
            _after_env(ctx, cfg, env_path)
            success("RabbitMQ users written from the restored .env.")
        # The provenance signer of a .env from before the module, or issued by an authority the restore replaced.
        if (result.env_restored or result.tls_restored) and ctx.env_file and ctx.project_dir:
            from faden_cli.core.provenance_keys import ensure_step as provenance_keys_step  # noqa: PLC0415

            provenance_keys_step(Path(ctx.project_dir), Path(str(ctx.env_file)))
        if result.env_restored and ctx.project_dir:  # again: the provenance step can write keys too
            _refuse_made_up_keys(
                Path(str(ctx.project_dir)), kept.env_path or Path(str(ctx.env_file)), taken,
            )
    except KeyRecordError as exc:
        raise _GoBack(f"A write of the restored .env was refused: {exc.message}") from exc
    except secret_files.KeyFileDiffers as exc:
        raise _GoBack(
            f"The backup's .env has no value for {', '.join(exc.names)}, and a new one would replace the key in "
            f"{Path(str(ctx.project_dir)) / secret_files.FOLDER} that this server's data is sealed with. "
            "Restore with --skip-env, which keeps this server's .env"
        ) from exc


def _why_back(exc: BaseException) -> str:
    """What stopped the restore after the swap, said before it goes back."""
    if isinstance(exc, _GoBack):
        return exc.why
    if isinstance(exc, KeyboardInterrupt):
        return "The restore was interrupted after the databases were swapped"
    if isinstance(exc, _Ended):
        what = _STOPPED_BY.get(str(exc), "a signal")
        return f"The restore was stopped by {exc} ({what}) after the databases were swapped"
    return f"A step after the databases were swapped failed: {_reason(exc)}"


def _reason(exc: BaseException) -> str:
    """One line for *exc*: its first line; for a step that ended the process, that it said why above."""
    if isinstance(exc, SystemExit):
        return "it stopped with the error above"
    lines = str(exc).strip().splitlines()
    return lines[0] if lines else type(exc).__name__


def _attempt[T](problems: list[str], what: str, run: Callable[[], T]) -> T | None:
    """One step of going back: its error is noted under *what* (None returned); the next step still runs."""
    try:
        return run()
    except (Exception, SystemExit) as exc:
        problems.append(f"{what}: {_reason(exc)}")
        return None


def _refuse_made_up_keys(install: Path, env_path: Path, env_taken: bytes | None) -> None:
    """Raise :class:`secret_files.KeyFileDiffers` if the restored ``.env`` has a sealing key the backup's had not.

    Such a value was made up after the restore (``fill_required_env``: MCP's key while MCP is off, a published
    key with ``FADEN_ALLOW_PUBLISHED_KEYS``), while this server's key file can hold the key its data is sealed
    with. The backup's own values may replace the files: the restore puts their data in. *env_taken* is the
    backup's ``.env.bak`` as the restore read it (``read_env_snapshot``).
    """
    from faden_cli.core.key_record import parse_env  # noqa: PLC0415

    taking = parse_env(env_taken) if env_taken is not None else {}
    secret_files.check(install, env_path, taking=taking)


def _sync_env(ctx: ComposeContext) -> None:
    """The restored ``.env`` and key record on disk (fsync), before the databases they open replace the old ones.

    Every writer already writes them durably (``private_files.write_durable``); this makes sure of it in one
    place, right before ``drop_old``, after which a restore cannot go back.
    """
    from faden_cli.core import key_record, private_files  # noqa: PLC0415

    if ctx.env_file is None:
        return
    env_path = Path(str(ctx.env_file))
    for path in (env_path, key_record.path_for(env_path)):
        if path.is_file():
            private_files.sync_file(path)
    private_files.sync_dir(env_path.parent)


def _go_back(
    ctx: ComposeContext,
    cfg: FadenConfig,
    names: list[str],
    *,
    swapped: list[restore_swap.Swapped],
    kept: Kept | None,
    result: RestoreResult,
    why: str,
) -> Outcome:
    """Put everything back as before the restore and start it; says exactly what did not go back.

    Each step runs whatever the one before did (:func:`_attempt`): what failed is named, and the rest still
    goes back. No stop and no output that fails cuts it short (:meth:`_Stops.hold`). What an error says is
    printed as it is, never read as markup (rich.markup.escape): a bracket in it would otherwise stop the
    going back.
    """
    console.print(
        f"\n[bold red]{escape(why)}.[/bold red] [bold cyan]Putting everything back as it was…[/bold cyan]"
    )
    problems, started = _put_everything_back(ctx, cfg, names, swapped=swapped, kept=kept, result=result)
    messages = [f"{escape(why)}."]
    if problems:
        messages.append("Not everything went back as it was before the restore:")
        messages.extend(f"  - {escape(line)}" for line in problems)
        if kept is not None:
            messages.append(f"  What the restore replaced is kept in {escape(str(kept.work_dir))}.")
    else:
        what = "the databases" + (", .env, the volumes and the certificate material" if kept is not None else "")
        messages.append(f"Everything the restore changed went back: {what} are as they were before the restore.")
        if kept is not None:
            kept.discard()
    if started is None:
        messages.append(
            "The install as it was before the restore was not started: with the databases or files named "
            "above not back, its keys and its data would not match. Put them back, then start it with "
            "`faden up`."
        )
        return Outcome(False, result=result, messages=messages)
    how = f"docker compose up exited with {started}" if isinstance(started, int) else escape(started)
    messages.append(
        "The install as it was before the restore is running again."
        if started == 0
        else f"The install as it was before the restore did not start either ({how}): see `faden status`, "
             "and why with `faden logs <service>`."
    )
    return Outcome(False, result=result, messages=messages)


def _put_everything_back(
    ctx: ComposeContext,
    cfg: FadenConfig,
    names: list[str],
    *,
    swapped: list[restore_swap.Swapped],
    kept: Kept | None,
    result: RestoreResult,
) -> tuple[list[str], int | str | None]:
    """The steps of :func:`_go_back`: what did not go back, and docker compose up's exit code or failure.

    The files go back before the next compose command that starts something: every one writes the keys' files
    from ``.env`` first, and with the ``.env`` before the restore back they already hold its keys. The install
    starts only once its databases and files are back (None: not started): otherwise its services would hold
    keys other than the ones its data is sealed with. After the files, a key file takes no value from ``.env``
    that is kept nowhere: the ``.env`` can still be the backup's (core/secret_files.py, replaced). Postgres'
    password and RabbitMQ's users are written from the ``.env`` once it is back, whatever else did not go
    back: ``faden up`` does not write them.
    """
    problems: list[str] = []
    if _attempt(problems, "stopping the services", partial(_stop_services, ctx, names)):
        problems.append("the services could not all be stopped first")
    files_back = True
    if kept is not None:
        lines = _attempt(problems, "what the restore replaced", partial(put_back, kept, ctx))
        problems.extend(lines or [])
        files_back = lines == []
    ctx.kept_key_files = {}
    _attempt(problems, "starting the database server",
             partial(compose_up, ctx, services=[_POSTGRES], detach=True, wait=True, timeout=60))
    databases_back = False
    try:
        left = restore_swap.swap_back(swapped)
        databases_back = True
        problems.extend(f"the restored copy {line} could not be dropped" for line in left)
    except (Exception, SystemExit) as exc:
        problems.append(
            f"the databases: still the backup's ({_reason(exc)}); the ones before are "
            + ", ".join(s.name + restore_swap.OLD_SUFFIX for s in swapped if s.had_live)
        )
    if kept is not None and kept.env_path is not None and kept.env is not None and _env_back(kept):
        _attempt(problems, "Postgres' password and RabbitMQ's users from the .env before the restore",
                 partial(_after_env, ctx, cfg, kept.env_path))
    if not (files_back and databases_back):
        return problems, None
    started: int | str
    try:
        started = compose_up(ctx, detach=True, wait=True, timeout=_HEALTHY_WITHIN)
    except (Exception, SystemExit) as exc:
        started = _reason(exc)
    if result.tls_restored and _FRONT in names:
        _attempt(problems, "restarting nginx", partial(compose_restart, ctx, services=[_FRONT]))
    return problems, started


def _env_back(kept: Kept) -> bool:
    """Whether the ``.env`` on disk is the one the restore kept."""
    try:
        return kept.env_path is not None and kept.env_path.read_bytes() == kept.env
    except OSError:
        return False


def _mark_release(install: Path, env_file: object, manifest: dict, *, env_restored: bool) -> str | None:
    """After a healthy restore that put back the backup's ``.env``: the marker names the release it runs.

    A restore never unpacks deployment files, so the marker (``.faden-release``) still named the release that
    ``faden deploy`` or ``faden upgrade`` unpacked last. After going back to an earlier release, that
    release's ``faden`` refused the install as newer than itself. The manifest names the backup's release; a
    backup without one, its ``.env`` (``VERSION``). A source checkout has no marker and gets none, and a value
    that is no release version leaves the marker as it is. Returns the release, or None.
    """
    from faden_cli.core import bundle  # noqa: PLC0415
    from faden_cli.core.env_gen import read_env_file  # noqa: PLC0415
    from faden_cli.core.release_feed import parse_version  # noqa: PLC0415

    if not env_restored or bundle.installed_release(install) is None:
        return None
    release = str(manifest.get("release") or "").strip()
    if not release and env_file:
        env_path = Path(str(env_file))
        if env_path.is_file():
            release = str(read_env_file(env_path).get("VERSION") or "").strip()
    if not release or parse_version(release) is None:
        return None
    if bundle.installed_release(install) == release:
        return release
    try:
        bundle.mark_release(install, release)
    except OSError as exc:
        warning(f"{install / bundle.MARKER} could not be written ({exc}). "
                f'Write {{"version": "{release}"}} into it, or `faden deploy` refuses this install.')
        return None
    return release


def _still_to_do(release: str | None) -> None:
    """One line after going back to another release: its ``faden``, then ``faden deploy`` for its files."""
    from faden_cli import __version__  # noqa: PLC0415
    from faden_cli.core.release_feed import cli_install_command  # noqa: PLC0415
    from faden_cli.core.update_check import installer  # noqa: PLC0415

    if release is None or release == __version__:
        return
    command = cli_install_command(installer(), release, latest=False)
    info(f"Still to do: install the faden of {release} (`{command}`), "
         "then run `faden deploy`, which brings back that release's deployment files.")
