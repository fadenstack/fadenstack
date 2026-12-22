"""``faden backup`` — create a backup of all databases and config.

Examples:
    faden backup                          # backup to ./backups
    faden backup --output-dir /mnt/bak    # custom output directory
    faden backup --include-volumes        # also snapshot Docker volumes
    faden backup --db-only                # databases only, skip .env
    faden backup --retain 3               # keep only 3 most recent
    faden backup schedule                 # every night at 03:00, keep 7
    faden backup schedule --off           # stop the nightly backup
    faden backup key create               # encrypt backups; the recovery key is shown once
    faden backup key check                # does a kept copy of the recovery key still match?
    faden backup env <folder> --only KEY  # one line of a backup's .env, also of an encrypted one
"""

from __future__ import annotations

import getpass
import os
import sys
from collections.abc import Callable
from pathlib import Path

import click

from faden_cli.core import backup_crypto, backup_key
from faden_cli.core.backup import BACKUP_KINDS, DEFAULT_KIND, create_backup, is_backup
from faden_cli.core.backup_crypto import KeyTextError
from faden_cli.core.compose import build_context_from_config
from faden_cli.core.console import console, error, info, success, warning
from faden_cli.core.private_files import private_dir, write_new_private
from faden_cli.core.settings import load_config


@click.group("backup", invoke_without_command=True)
@click.option(
    "--output-dir",
    type=click.Path(file_okay=False),
    default="backups",
    show_default=True,
    help="Directory to store backups in.",
)
@click.option(
    "--include-volumes",
    is_flag=True,
    default=False,
    help="Also snapshot the install's Docker volumes: knowledge-base uploads, MinIO, logs, traces, Grafana"
    " (not Postgres's data, whose dumps are the backup, nor the models).",
)
@click.option(
    "--retain",
    type=int,
    default=5,
    show_default=True,
    help="Keep only the N most recent backups of this kind (nightly, manual and upgrade backups count apart).",
)
@click.option(
    "--kind",
    type=click.Choice(BACKUP_KINDS),
    default=DEFAULT_KIND,
    hidden=True,
    help="What the backup is, recorded in it; --retain only counts backups of the same kind. The nightly timer sets it.",
)
@click.option(
    "--db-only",
    is_flag=True,
    default=False,
    help="Dump databases only (skip .env and volumes).",
)
@click.option("-y", "--yes", is_flag=True, default=False, help="Skip confirmation prompt.")
@click.pass_context
def backup_cmd(
    click_ctx: click.Context,
    *,
    output_dir: str,
    include_volumes: bool,
    retain: int,
    kind: str,
    db_only: bool,
    yes: bool,
) -> None:
    """Create a backup of Fadenstack databases, config, and optionally volumes."""
    if click_ctx.invoked_subcommand is not None:
        return
    console.print("\n[bold magenta]fadenstack — Backup[/bold magenta]\n")

    cfg = load_config()
    ctx = build_context_from_config(cfg)

    output_path = Path(output_dir)
    if not output_path.is_absolute():
        output_path = cfg.install_path / output_path

    if not yes:
        click.confirm(
            f"Create backup in {output_path}?",
            default=True,
            abort=True,
        )

    try:
        result = create_backup(
            ctx,
            output_dir=output_path,
            include_volumes=include_volumes,
            db_only=db_only,
            retain=retain,
            kind=kind,
        )
    except (Exception, SystemExit) as exc:
        # Stopped on the way (a key file that differs, a full disk): recorded too, by the exception's kind only.
        if not (isinstance(exc, SystemExit) and exc.code in (0, None)):
            record_failure(kind, [f"stopped: {type(exc).__name__}"])
        raise

    if not result.ok:
        for msg in result.errors:
            error(msg)
        record_failure(kind, result.errors)
        sys.exit(1)

    console.print()
    success(f"Backup created: {result.backup_dir}")
    from faden_cli.core.backend_tool import record_event  # noqa: PLC0415

    # A nightly backup nobody watches, written in plain form: said in its log and, more loudly, in the audit
    # trail administrators read in the console, every night until the install has a backup key.
    unencrypted_nightly = kind == "nightly" and not result.encrypted_to
    if unencrypted_nightly:
        warning(
            "This nightly backup is NOT encrypted: the install has no backup key. It holds every key and database "
            "of the install in plain form. Make the key: faden backup key create"
        )
    record_event(
        "backup.create", "install", Path(str(result.backup_dir)).name,
        metadata={
            "kind": kind, "databases": len(result.databases), "volumes": list(result.volumes or []),
            "encrypted_to": result.encrypted_to or None,
            **(
                {"warning": "not encrypted: no backup key (faden backup key create)"}
                if unencrypted_nightly else {}
            ),
            # Names only: the recorded keys .env lacked or held with another value, so nothing was rotated.
            **({"rotation_held": list(result.rotation_held)} if result.rotation_held else {}),
        },
        severity="high" if unencrypted_nightly or result.rotation_held else "normal",
    )
    console.print(f"  Databases: {', '.join(result.databases)}")
    if result.env_snapshot:
        console.print(f"  .env snapshot: {result.env_snapshot}")
    if result.volumes:
        console.print(f"  Volumes: {', '.join(result.volumes)}")
    if result.tls_material:
        console.print(
            f"  Certificate material: {len(result.tls_material)} file(s), private keys among them;"
            " keep the backup as private as .env"
        )
    if result.manifest_path:
        console.print(f"  Manifest: {result.manifest_path.name}")
    if result.encrypted_to:
        console.print(f"  Encrypted to the backup key {result.encrypted_to}: restoring it takes the recovery key.")
    if note := backup_key.reminder(cfg.install_path):
        warning(note)
    warn_leftover_copies(output_path)
    if result.rotation_held:
        # Exit 1 so the nightly unit shows failed and someone looks: the backup itself is kept.
        error(
            f"The backup was kept ({Path(str(result.backup_dir)).name}), but no older backup was rotated away: .env "
            f"disagrees with the key record ({', '.join(result.rotation_held)}). Exit code 1 until .env holds the "
            "recorded keys again (Help: Backups, The key record)."
        )
        sys.exit(1)


@backup_cmd.command("schedule")
@click.option("--at", "at", default="03:00", show_default=True, help="Time of day, HH:MM (server time).")
@click.option("--retain", type=int, default=7, show_default=True, help="Keep the N most recent nightly backups.")
@click.option("--off", is_flag=True, default=False, help="Stop the nightly backup.")
def schedule_cmd(*, at: str, retain: int, off: bool) -> None:
    """Back up every night, keeping the most recent few.

    The backups land in <install_dir>/backups/, on the same disk as the
    data: copy them elsewhere too (or pass --output-dir to a mounted disk
    with `faden backup` from your own scheduler).
    """
    from faden_cli.core import schedule  # noqa: PLC0415

    if not schedule.available():
        error("No systemd user manager or cron here: schedule `faden backup -y` with your own scheduler.")
        sys.exit(1)
    if off:
        if schedule.remove():
            success("Nightly backup stopped.")
        else:
            info("No nightly backup was scheduled.")
        record_schedule(on=False)
        return
    try:
        hour, minute = (int(part) for part in at.split(":", 1))
        if not (0 <= hour < 24 and 0 <= minute < 60):  # noqa: PLR2004
            raise ValueError
    except ValueError:
        error(f"--at wants HH:MM, got {at!r}.")
        sys.exit(2)
    if retain < 1:
        error("--retain must keep at least one backup.")
        sys.exit(2)
    cfg = load_config()
    if not cfg.install_dir:
        error("No install to back up: run `faden deploy` first.")
        sys.exit(1)
    backups = private_dir(cfg.install_path / "backups")
    try:
        how, warnings = schedule.install(hour=hour, minute=minute, retain=retain, log=backups / "backup.log")
    except (RuntimeError, OSError) as exc:
        error(f"Could not schedule the backup: {exc}")
        sys.exit(1)
    success(f"Backing up every night at {hour:02d}:{minute:02d}, keeping {retain}: {backups} ({how})")
    record_schedule(on=True, at=f"{hour:02d}:{minute:02d}", retain=retain)
    for message in warnings:
        warning(message)
    warning("The backups are on the same disk as the data; copy them elsewhere too.")


# ── The backup key ────────────────────────────────────────────────


def _install() -> Path:
    cfg = load_config()
    if not cfg.install_dir:
        error("No install here: run `faden deploy` first.")
        sys.exit(1)
    return cfg.install_path


def key_text(content: str) -> str:
    """The key in a file's or a prompt's *content*: its last line that is not empty (a key file explains itself)."""
    lines = [line.strip() for line in content.splitlines() if line.strip()]
    return lines[-1] if lines else ""


#: The failure messages a failed backup's audit event keeps, and how much of each.
_REASONS, _REASON_CHARS = 5, 300


def record_failure(kind: str, errors: list[str]) -> None:
    """Record a backup that failed in the audit trail: the console tells administrators of a failed nightly one.

    The messages name databases, files and paths, never a key or a value.
    """
    from faden_cli.core.backend_tool import record_event  # noqa: PLC0415

    record_event(
        "backup.failed", "install", kind,
        metadata={"kind": kind, "errors": [message[:_REASON_CHARS] for message in errors[:_REASONS]]},
        severity="high",
    )


def record_schedule(*, on: bool, at: str = "", retain: int = 0) -> None:
    """Record that the nightly backup was switched on or off: the console then tells of a night without one."""
    from faden_cli.core.backend_tool import record_event  # noqa: PLC0415

    record_event(
        "backup.schedule", "install", "nightly",
        metadata={"on": on, **({"at": at, "retain": retain} if on else {})}, severity="normal",
    )


def warn_leftover_copies(backups_root: Path) -> list[Path]:
    """Name each decrypted copy a restore that did not end left in a backup, with the command that removes it."""
    found = backup_crypto.leftover_copies(backups_root)
    for path in found:
        warning(
            f"A restore that did not end left a decrypted copy of an encrypted backup: {path}. It holds every key "
            f"and database of that backup in plain form. Unless a restore is running now, remove it: rm -rf {path}"
        )
    return found


#: Recovery keys typed wrong before the command stops.
KEY_ATTEMPTS = 3


def with_recovery_key[Opened](
    backup_path: Path, key_file: Path | None, install: Path | None,
    use: Callable[[backup_crypto.RecoveryKey], Opened],
) -> Opened:
    """Call *use* with the recovery key of the encrypted backup: from *key_file*, still on the server, or asked.

    *install* is the install whose recovery key may still be on the server (None: no install here).
    """
    index = backup_crypto.read_index(backup_path) or {}
    info(f"This backup is encrypted to the backup key {index.get('key_id') or 'unknown'}.")
    left = backup_key.pending(install) if install is not None else None
    given = key_file or left
    if left is not None and key_file is None:
        info(f"Using the recovery key still on this server ({left}).")
    for attempt in range(1, KEY_ATTEMPTS + 1):
        text = key_text(given.read_text(encoding="utf-8")) if given else click.prompt("Recovery key", hide_input=True)
        try:
            return use(backup_crypto.RecoveryKey.from_text(text))
        except (backup_crypto.KeyTextError, backup_crypto.OpenError) as exc:
            error(f"The backup does not open with that key: {exc}")
            if given or attempt == KEY_ATTEMPTS:
                sys.exit(1)
    sys.exit(1)


def _name(line: str) -> str:
    """The name a ``.env`` line sets (also after ``export``)."""
    name = line.split("=", 1)[0].strip()
    return name.removeprefix("export ").strip()


def _who() -> str:
    """The account that runs the command, for the audit trail.

    On POSIX from the user database by the effective user id: ``getpass.getuser()`` takes LOGNAME or USER
    first, which the caller sets. Windows has no such database; there it is the login name.
    """
    try:
        if os.name != "nt":
            import pwd  # noqa: PLC0415 -- POSIX only

            return pwd.getpwuid(os.geteuid()).pw_name
        return getpass.getuser()
    except Exception:  # no name for the id (a container's user, a service account): say so rather than fail
        return "unknown"


@backup_cmd.command("env")
@click.argument("backup_dir", type=click.Path(exists=True, file_okay=False, path_type=Path))
@click.option(
    "--key-file", type=click.Path(exists=True, dir_okay=False, path_type=Path), default=None,
    help="Read the recovery key from this file instead of asking for it (an encrypted backup).",
)
@click.option("--only", "only", multiple=True, metavar="NAME", help="Show just the line of NAME (repeatable).")
@click.option(
    "--output", type=click.Path(dir_okay=False, path_type=Path), default=None,
    help="Save it to this new file, readable by you only, instead of showing it.",
)
def env_cmd(*, backup_dir: Path, key_file: Path | None, only: tuple[str, ...], output: Path | None) -> None:
    """Show or save the .env of a backup, also of an encrypted one, without restoring anything.

    An encrypted backup's .env is decrypted in memory, with the recovery key; nothing else of the backup is
    opened, and nothing is written but the file --output names. The audit trail records who read which
    backup's .env, never a value.
    """
    backup_path = backup_dir.resolve()
    if not is_backup(backup_path):
        error(f"{backup_path} is not a backup: it has no manifest.json and no {backup_crypto.INDEX}.")
        sys.exit(1)
    if output is not None and output.exists():
        error(f"{output} exists already. Name a new file.")
        sys.exit(1)
    encrypted = backup_crypto.is_encrypted(backup_path)
    # Told before the recovery key is asked for.
    if not (backup_path / (".env.bak" + (backup_crypto.SUFFIX if encrypted else ""))).is_file():
        error("This backup holds no .env (it was made with --db-only).")
        sys.exit(1)
    cfg = load_config()
    if encrypted:
        data = with_recovery_key(
            backup_path, key_file, cfg.install_path if cfg.install_dir else None,
            lambda key: backup_crypto.read_file(backup_path, ".env.bak", key),
        )
    else:
        data = (backup_path / ".env.bak").read_bytes()
    text = data.decode("utf-8", errors="replace")
    if only:
        wanted = set(only)
        lines = [line for line in text.splitlines() if _name(line) in wanted]
        missing = sorted(wanted - {_name(line) for line in lines})
        if missing:
            warning(f"Not in this .env: {', '.join(missing)}.")
        text = "".join(line + "\n" for line in lines)
    from faden_cli.core.backend_tool import record_event  # noqa: PLC0415

    def record(saved: bool) -> None:
        # Not recorded when the backend is not running (a server being rebuilt): said.
        record_event(
            "backup.env.read", "backup", backup_path.name,
            metadata={"by": _who(), "lines": sorted(only) or "all", "saved": saved, "encrypted": encrypted},
        )

    if output is not None:
        # A new file only: something that appeared since the check above, or a link, is not written through.
        try:
            write_new_private(output, text.encode("utf-8"))
        except OSError as exc:
            record(saved=False)
            error(f"{output} could not be written ({type(exc).__name__}). Name a new file.")
            sys.exit(1)
        record(saved=True)
        success(f"Saved to {output}, readable by you only. It holds keys: delete it once you are done.")
        return
    record(saved=False)  # who read it, before it is shown
    click.echo(text, nl=False)


@backup_cmd.group("key")
def key_group() -> None:
    """The backup key: every backup is encrypted to it, and only its recovery key restores one."""


@key_group.command("create")
@click.option(
    "--write-to",
    type=click.Path(dir_okay=False, path_type=Path),
    default=None,
    help="Write the recovery key to this file (a USB stick, never inside the install folder) instead of showing it.",
)
@click.option(
    "--replace", is_flag=True, default=False,
    help="Make a new key although there is one. The backups made so far still need the old recovery key.",
)
@click.option(
    "-y", "--yes", is_flag=True, default=False,
    help="Unattended: leave the recovery key in the install folder until `faden backup key confirm`.",
)
def key_create_cmd(*, write_to: Path | None, replace: bool, yes: bool) -> None:
    """Make the backup key. The recovery key is shown once, and two groups of it are asked back."""
    install = _install()
    key = backup_key.create(install, unattended=yes, write_to=write_to, replace=replace)
    success(f"From now on every backup is encrypted to the backup key {key.id}.")
    from faden_cli.core.backend_tool import record_event  # noqa: PLC0415

    record_event(
        "backup.key.create", "install", key.id,
        metadata={"replaced": replace, "left_on_server": yes and write_to is None},
    )
    if note := backup_key.reminder(install):
        warning(note)


@key_group.command("confirm")
def key_confirm_cmd() -> None:
    """After an unattended deploy: prove a copy of the recovery key is kept, then remove it from the server."""
    install = _install()
    if backup_key.confirm(install):
        from faden_cli.core.backend_tool import record_event  # noqa: PLC0415

        current = backup_key.recipient(install)
        record_event("backup.key.confirm", "install", backup_key.backup_crypto.key_id(current) if current else "")


@key_group.command("check")
@click.option(
    "--key-file", type=click.Path(exists=True, dir_okay=False, path_type=Path), default=None,
    help="Read the recovery key from this file instead of asking for it.",
)
def key_check_cmd(*, key_file: Path | None) -> None:
    """Check that a kept copy of the recovery key is still this install's: nothing is stored.

    Do it once a year, and with every restore test.
    """
    install = _install()
    text = key_text(key_file.read_text(encoding="utf-8")) if key_file else click.prompt(
        "Recovery key", hide_input=True,
    )
    try:
        found = backup_key.check(install, text)
    except (KeyTextError, backup_key.KeyMissingError) as exc:
        error(f"{exc}")
        sys.exit(1)
    success(f"This is the install's backup key ({found}): it opens the backups made with it.")


@key_group.command("status")
def key_status_cmd() -> None:
    """Whether backups are encrypted, to which key, and what is still to do."""
    install = _install()
    current = backup_key.recipient(install)
    if current is not None:
        info(f"Backups are encrypted to the backup key {backup_key.backup_crypto.key_id(current)}.")
    if note := backup_key.reminder(install):
        warning(note)


