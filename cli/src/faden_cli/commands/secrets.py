"""``faden secrets`` -- the keys that seal an install's stored data.

Examples:
    faden secrets status                  # which keys are published defaults; is a rotation unfinished
    faden secrets rotate                  # new random keys, every stored value re-sealed
    faden secrets rotate --only settings  # just the settings master key
    faden secrets rotate --only provenance  # a new signer, new hash and watermark key versions
    faden secrets rotate --resume         # finish a rotation that stopped
"""

from __future__ import annotations

import sys
from typing import Any, NoReturn

import click
from rich.table import Table

from faden_cli.core import secret_rotation as rotation
from faden_cli.core.console import console, error, info, success, warning
from faden_cli.core.env_gen import ALLOW_PUBLISHED_KEYS, CREDENTIAL_PEPPER, read_env_file
from faden_cli.core.settings import load_config


def _config():  # noqa: ANN202
    cfg = load_config()
    if not cfg.install_dir:
        error(
            "No install directory configured.\n"
            "  Run 'faden deploy' first, or set install_dir in faden.yaml."
        )
        sys.exit(1)
    return cfg


def _hash_key_versions(env: dict[str, str]) -> str:
    """How many provenance hash-key and watermark-key versions .env holds: counts, never a key."""
    from faden_cli.core import provenance_keys as pk  # noqa: PLC0415

    shown: list[str] = []
    for name in pk.VERSIONED_KEYS:
        try:
            count = len(pk.parse_versions(env.get(name, ""), name))
        except pk.ProvenanceKeyError:
            shown.append(f"[red]{name} does not read[/red]")
            continue
        label = pk.LABELS[name]
        missing = f"[red]no {label}[/red] (faden up makes one)"
        shown.append(f"{count} {label} version(s)" if count else missing)
    return ", ".join(shown) + ", all kept"


def _shown(state: rotation.KeyState, env: dict[str, str], profiles: list[str]) -> str:
    """A key's state in the status table."""
    scope = state.scope
    if scope.profile and scope.profile not in profiles:
        shown = "[dim]module off[/dim]"
    elif state.in_openbao:
        shown = "[cyan]in OpenBao[/cyan] (.env holds a placeholder; `faden secrets move-back` puts the key back)"
    elif not state.present:
        shown = {
            "chat": "[dim]not set (stored unencrypted)[/dim]",
            "provenance": "[red]not set[/red] (faden up issues it)",
        }.get(scope.name, "[red]not set[/red]")
    elif scope.name == "provenance":
        shown = f"[green]set[/green], {_hash_key_versions(env)}"
    elif state.published:
        shown = "[red]published default[/red] (anyone who reads the source code knows it)"
    else:
        shown = "[green]own random value[/green]"
    if state.unfinished:
        shown += " [yellow]- rotation unfinished[/yellow]"
    return shown


@click.group("secrets")
def secrets_group() -> None:
    """The keys that seal stored data: see which are defaults, and rotate them."""


@secrets_group.command("status")
def status_cmd() -> None:
    """Which keys are published defaults, and whether a rotation is unfinished. Never prints a key."""
    cfg = _config()
    env = read_env_file(cfg.env_path)
    states = rotation.key_states(env, cfg.profiles)

    table = Table(title="Keys that seal stored data", show_header=True, header_style="bold cyan")
    table.add_column("Key")
    table.add_column("Seals")
    table.add_column("State")
    for state in states:
        table.add_row(state.scope.key, state.scope.seals, _shown(state, env, cfg.profiles))
    console.print(table)

    other = [name for name, value in rotation.OTHER_PUBLISHED.items() if env.get(name) == value]
    if other:
        warning(
            f"{', '.join(other)} (Langfuse) are published defaults too. `faden secrets rotate` does not cover "
            "them; `faden upgrade` replaces them and seals Langfuse's stored values again (Help: Rotating keys, "
            "Langfuse keys)."
        )
    if env.get(CREDENTIAL_PEPPER):
        info(f"{CREDENTIAL_PEPPER} is set: rotating the keys leaves the machines connected.")
    else:
        warning(
            f"{CREDENTIAL_PEPPER} is not in .env. `faden upgrade` adds it; rotate only after that, or the "
            "machines would have to enroll again."
        )
    if env.get(ALLOW_PUBLISHED_KEYS) == "true":
        warning(f"{ALLOW_PUBLISHED_KEYS}=true: the services start with a published key and warn at every start.")

    from faden_cli.commands.backup import warn_leftover_copies  # noqa: PLC0415

    warn_leftover_copies(cfg.install_path / "backups")
    unfinished = [s.scope.name for s in states if s.unfinished]
    if unfinished:
        warning(f"Unfinished rotation ({', '.join(unfinished)}). Finish it: faden secrets rotate --resume")
    elif any(s.published and s.applicable for s in states):
        info("Replace the published keys: faden secrets rotate")


@secrets_group.command("rotate")
@click.option(
    "--only",
    "only",
    type=click.Choice(rotation.SCOPE_NAMES),
    multiple=True,
    help="Rotate just this key (repeatable). Default: every key the install uses.",
)
@click.option("--resume", is_flag=True, help="Finish a rotation that stopped (running the command again does the same).")
@click.option(
    "--skip-unreadable",
    is_flag=True,
    help="Leave stored values that neither the new nor the old key opens as they are, instead of stopping.",
)
@click.option("-y", "--yes", is_flag=True, help="Skip the confirmation.")
def rotate_cmd(*, only: tuple[str, ...], resume: bool, skip_unreadable: bool, yes: bool) -> None:
    """Replace the keys that seal stored data with new random ones.

    Takes a backup, writes the new keys to .env next to the old ones, restarts the services that use them
    behind the maintenance page, re-seals every stored value in one transaction per database, checks it,
    and only then drops the old keys. Ends with a backup that holds the new keys. The machines stay
    connected. If it stops, run it again.

    The provenance engine gets a new signing key and certificate, and a new version of the hash keys and of
    the text watermark keys; every earlier version stays, since what was hashed or watermarked with it is
    checked with it. A model takes the new watermark key when it next starts.
    """
    from faden_cli.core import key_record  # noqa: PLC0415

    cfg = _config()
    # Before the backup and before any new key: with a recorded key gone from .env nothing may go on (15 V0b).
    try:
        key_record.require_recorded(cfg.env_path)
    except key_record.KeyRecordError as exc:
        error(exc.message)
        sys.exit(1)
    env = read_env_file(cfg.env_path)
    try:
        plan = rotation.make_plan(env, cfg.profiles, list(only) or None, resume=resume)
    except rotation.RotationError as exc:
        error(str(exc))
        sys.exit(1)

    console.print("\n[bold magenta]fadenstack - Rotating keys[/bold magenta]\n")
    if plan.mode == "resume":
        info("A rotation is unfinished; this run finishes it before anything else.")
    for scope in plan.scopes:
        console.print(f"  [bold]{scope.key}[/bold] {'seals' if scope.renew is None else 'is for'} {scope.seals}")
    if plan.deferred:
        info("Then run it again for: " + ", ".join(s.name for s in plan.deferred))
    console.print(
        "\nThe platform shows the maintenance page while the services restart and the values are re-sealed."
    )
    if not yes:
        click.confirm("Proceed?", default=True, abort=True)

    ops = rotation.ComposeOperations(cfg)
    try:
        results = rotation.rotate(
            ops, plan, skip_unreadable=skip_unreadable, say=lambda line: console.print(f"[dim]{line}[/dim]"),
        )
    except rotation.RotationError as exc:
        error(str(exc))
        sys.exit(1)

    console.print()
    for line in rotation.summary_lines(results):
        console.print(line)
    # The sealing keys' old values go once everything is re-sealed; the provenance keys' versions all stay.
    sealing = [s for s in plan.scopes if s.previous]
    provenance = any(s.name == "provenance" for s in plan.scopes)
    kept = " The provenance keys' earlier versions stay." if provenance else ""
    success("Keys rotated. Machines stay connected"
            + ("; the old keys are gone from .env." if sealing else ".") + kept)
    from faden_cli.core.backend_tool import record_event  # noqa: PLC0415

    record_event("secrets.rotate", "install", "keys", metadata={"scopes": [s.name for s in plan.scopes]})
    if any(scope.name == "chat" for scope in plan.scopes):
        # A rotation re-seals what was sealed; what was stored in plain text is sealed with the new key now.
        from faden_cli.core.sealing import seal_and_report  # noqa: PLC0415

        seal_and_report()
    if plan.deferred:
        info("Not yet rotated: " + ", ".join(s.name for s in plan.deferred) + " (run faden secrets rotate again).")


@secrets_group.command("seal")
def seal_cmd() -> None:
    """Seal the chats stored in plain text: from before the install had a key, or before a column was sealed.

    Runs while the platform is in use, in batches; run it again to finish a run that stopped. Values that look
    sealed but open with no key are counted and left as they are.
    """
    from faden_cli.core.sealing import seal_and_report  # noqa: PLC0415

    if not seal_and_report():
        sys.exit(1)


@secrets_group.command("clear-unreadable")
def clear_unreadable_cmd() -> None:
    """Clear, for good, the stored values that no key in .env opens, after a backup no rotation removes.

    For an install whose older release replaced a key, when no backup holds the .env the values were sealed
    with: `faden upgrade` stops at its key check, `faden up` and `faden deploy` too. It lists what does not
    open, per service, key and column, asks you to type the count at a terminal, keeps an encrypted backup,
    clears exactly those values (values that open stay), restarts the services, checks the keys again and
    records it in the audit trail. There is no -y, and it does not read a confirmation from a pipe.
    Help: Backups, The key record.
    """
    from pathlib import Path  # noqa: PLC0415

    from faden_cli import __version__  # noqa: PLC0415
    from faden_cli.core import backup_key, key_check, key_record, unreadable  # noqa: PLC0415
    from faden_cli.core.bundle import installed_release  # noqa: PLC0415
    from faden_cli.core.compose import build_context_from_config, up  # noqa: PLC0415

    if not _interactive():
        _stop("faden secrets clear-unreadable needs a terminal, to type the confirmation: nothing was changed.")
    cfg = _config()
    install = Path(cfg.install_path)
    ctx = build_context_from_config(cfg)
    if backup_key.recipient(install) is None:
        _stop(
            "This clears values for good, after an encrypted backup they can come back from: the install has no "
            "backup key. Make it first: faden backup key create. Nothing was changed."
        )
    # This release's images, as the upgrade's key check: the ones running may be too old to carry the tools.
    release = installed_release(install)
    version, pull = (__version__, True) if release is not None else (None, False)
    console.print("[dim]Looking for stored values no key in .env opens (read only)…[/dim]")
    if up(ctx, services=["postgres"], detach=True, wait=True, timeout=60) != 0:
        _stop("PostgreSQL did not start: see `faden status`. Nothing was changed.")
    try:
        found = unreadable.plan(ctx, cfg.profiles, version=version, pull=pull)
    except (key_check.PullError, key_check.ClearError, OSError) as exc:
        _stop(f"{key_check.redact(str(exc))}. Nothing was changed.")
    if not _show_plan(found):
        return
    _confirm(found.total)
    kept = _kept_backup(ctx, install)
    _, came_back = _clear_and_restart(ctx, install, found, kept)
    down = "" if came_back else "\n  The services did not all come back after clearing: `faden status`, then `faden up`."
    # The check again, strictly, with the same images: every service must pass, or the key record stays unwritten.
    after, _ = key_check.precheck(ctx, cfg.profiles, version=version, pull=False, strict=True)
    if not key_check.passed_strictly(after, cfg.profiles):
        _stop(
            "The keys do not pass the check after clearing, so the key record was not written:\n"
            + "\n".join(f"  {line}" for line in [*after.failed, *after.errors] or ["no service passed"])
            + "\n  Run `faden secrets clear-unreadable` again; what was cleared is in the audit trail and the "
            f"backup {kept.backup_dir}." + down
        )
    key_record.save_from_env(cfg.env_path)
    success("The keys open the stored data; the key record is written (.faden-keys.json).")
    console.print(
        "\nRe-enter what was cleared (Help: Backups, The key record): provider API keys, MCP servers' headers and "
        "environment, and the console's secret settings."
    )
    if not came_back:
        # Done, and recorded: but nothing serves until the services run again, so the command has not succeeded.
        _stop(
            f"{found.total} value(s) were cleared, the clearing is in the audit trail (secrets.clear_unreadable) and "
            "the key record is written; but the services did not all come back after clearing.\n"
            "  Look at `faden status` (and `faden logs <service>`), then start them: `faden up`."
        )


def _stop(message: str) -> NoReturn:
    error(message)
    sys.exit(1)


def _interactive() -> bool:
    """Whether a person is at a terminal: standard input and output both are one (a pipe is not)."""
    return sys.stdin.isatty() and sys.stdout.isatty()


def _show_plan(found: Any) -> bool:
    """Say what does not open and what clearing does; whether there is anything to clear (refuses what cannot be)."""
    from faden_cli.core import key_check  # noqa: PLC0415

    for line in found.unchecked:
        warning(line)
    if blocked := found.cannot_clear():
        _stop(
            "These values open with no key in .env, and clearing them would break the install:\n"
            + "\n".join(f"  {line}" for line in blocked)
            + f"\n  Nothing was changed. {key_check.REMEDY.split(' If no backup')[0]}"
        )
    for item in found.found:
        for column, n in item.optional.items():
            info(f"{item.service}: {n} value(s) of {column} (an add-on's) open with no key; left as they are.")
    if not found.total:
        success("Nothing to clear: every stored value opens with the keys in .env.")
        return False
    console.print(f"\n[bold]{found.total} stored value(s) open with no key in .env:[/bold]")
    for line in found.lines():
        console.print(f"  {line}")
    console.print(
        "\nNobody can open them with these keys. If a backup holds the .env they were sealed with, put that .env\n"
        "back instead (Help: Backups, The key record). Clearing them is for good; a backup is kept first, from\n"
        "which they can still come back if the right .env turns up later."
    )
    return True


def _confirm(total: int) -> None:
    """The exact count typed, or nothing happens: there is no -y."""
    wanted = f"clear {total}"
    typed = click.prompt(f'Type "{wanted}" to clear them', default="", show_default=False)
    if typed.strip() != wanted:
        _stop("Not confirmed: nothing was changed.")


def _kept_backup(ctx: Any, install: Any) -> Any:
    """An encrypted backup of a kind no rotation removes, before anything is cleared; stops if there is none.

    A backup that was made but not encrypted is removed before stopping: it holds every key in plain form.
    """
    import shutil  # noqa: PLC0415

    from faden_cli.core import unreadable  # noqa: PLC0415
    from faden_cli.core.backup import create_backup  # noqa: PLC0415

    console.print("\n[bold cyan]A backup first (kept: no rotation removes it)…[/bold cyan]")
    kept = create_backup(ctx, output_dir=install / "backups", kind=unreadable.KEPT_KIND, retain=0)
    if kept.ok and not kept.encrypted_to:
        shutil.rmtree(kept.backup_dir, ignore_errors=True)
        _stop(
            f"The backup was not encrypted, so it was removed ({kept.backup_dir}): nothing was cleared. "
            "Check the backup key: faden backup key status."
        )
    if not kept.ok:
        _stop("\n".join([*kept.errors, "The backup failed: nothing was cleared."]))
    success(f"Backup: {kept.backup_dir} (encrypted to {kept.encrypted_to})")
    return kept


def _clear_and_restart(ctx: Any, install: Any, found: Any, kept: Any) -> tuple[dict[str, Any], bool]:
    """Each service clears what it listed, behind the maintenance page; the services restart to read what is left.

    The audit event is recorded on every path, with what was cleared: when a service fails, or the command is
    interrupted, after the services before it cleared their values (ASVS 5.0 V16). Returns what was cleared,
    and whether the services came back (the caller ends with exit code 1 when they did not).
    """
    from faden_cli.core import key_check, maintenance, unreadable  # noqa: PLC0415
    from faden_cli.core.compose import service_names, up  # noqa: PLC0415

    running = [name for name in unreadable.RESTARTED if name in service_names(ctx)]
    cleared: dict[str, Any] = {}
    with maintenance.during(install, reason="clear-unreadable", message="Clearing values no key opens."):
        try:
            unreadable.clear_all(found, into=cleared, say=info)
        except key_check.ClearError as exc:
            _record(cleared, kept, failure=str(exc))
            _stop(
                f"{key_check.redact(str(exc))}\n  What was cleared before stays cleared, and is in the audit trail; "
                f"all of it is in {kept.backup_dir}."
            )
        except BaseException as exc:  # Ctrl-C, a crash: what was cleared is recorded, then it goes on up
            _record(cleared, kept, failure=f"interrupted ({type(exc).__name__})")
            raise
        _record(cleared, kept)
        success(f"Cleared {found.total} value(s).")
        restarted = up(ctx, services=running, detach=True, no_deps=True, force_recreate=True, wait=True, timeout=180)
    return cleared, not running or restarted == 0


def _record(cleared: dict[str, Any], kept: Any, *, failure: str | None = None) -> None:
    """The audit event (severity high) in the backend's audit trail, and the same line in its log (Loki)."""
    from faden_cli.core import backend_tool, unreadable  # noqa: PLC0415

    metadata = unreadable.event(cleared, kept.backup_dir.name, failure=failure)
    backend_tool.record_event(unreadable.EVENT, "install", kept.backup_dir.name, metadata=metadata, severity="high")
    if not backend_tool.log_to_service(unreadable.log_line(metadata)):
        warning("The event is in the audit trail, but could not be written to the backend's log.")
