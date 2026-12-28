"""``faden upgrade`` — upgrade the running Fadenstack installation.

Performs a safe in-place upgrade:
  1. Pre-flight checks (Docker, disk)
  2. Auto-backup (unless --no-backup)
  3. Refresh the deployment files and .env (existing values kept), and
     switch on the modules on by default an administrator did not switch off
  4. Pull this release's images (an install made by ``faden deploy``
     from the published images), or rebuild them (a source checkout)
  5. Rolling restart: infra → migrators → app → modules
  6. Health gate: poll backend /api/health
  7. Print summary

Examples:
    faden upgrade                  # standard upgrade
    faden upgrade --no-backup      # skip pre-upgrade backup
    faden upgrade --no-build       # skip image rebuild
    faden upgrade --dry-run        # show what would happen
"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from pathlib import Path

import click

from faden_cli import __version__
from faden_cli.core.backup import create_backup
from faden_cli.core.bundle import installed_release, unpack
from faden_cli.core.compose import (
    HEALTHY_WITHIN,
    ComposeContext,
    build as compose_build,
    build_base_image,
    build_context_from_config,
    pull_base_images,
    up as compose_up,
)
from faden_cli.core import installation
from faden_cli.core.console import console, error, info, success, warning
from faden_cli.core.release_notice import accept_preview
from faden_cli.core.detect import detect_docker
from faden_cli.core.env_gen import default_env_vars, read_env_file, set_module_env, write_env_file
from faden_cli.core.registry import MODULES
from faden_cli.core.settings import load_config, save_config
from faden_cli.core.pii_runtime import options as pii_options


@click.command("upgrade")
@click.option("--no-backup", is_flag=True, default=False, help="Skip pre-upgrade backup.")
@click.option(
    "--backup-dir",
    type=click.Path(file_okay=False),
    default="backups",
    show_default=True,
    help="Directory for the pre-upgrade backup.",
)
@click.option("--no-build", is_flag=True, default=False, help="Skip image rebuild.")
@click.option("--no-cache", is_flag=True, default=False, help="Build images without cache.")
@click.option("--skip-doctor", is_flag=True, default=False, help="Skip pre-flight checks.")
@click.option(
    "--runtime-images",
    "runtime_images",
    default=None,
    metavar="ARCHS",
    help=(
        "Runtime images to fetch for machines. Choose all (Linux images), none, or comma-separated targets "
        "such as x86_64,aarch64. Include darwin-arm64 for a Mac cluster. The saved choice is used by default."
    ),
)
@click.option(
    "--dry-run",
    is_flag=True,
    default=False,
    help="Show what would happen without executing.",
)
@click.option(
    "--chat-retention-days",
    type=click.IntRange(min=0),
    default=None,
    help="Days a chat someone deleted is kept before it is erased for good (default 30; asked when not given).",
)
@click.option("-y", "--yes", is_flag=True, default=False, help="Skip confirmation prompt.")
@pii_options
def upgrade_cmd(
    *,
    no_backup: bool,
    backup_dir: str,
    no_build: bool,
    no_cache: bool,
    skip_doctor: bool,
    runtime_images: str | None,
    dry_run: bool,
    yes: bool,
    chat_retention_days: int | None = None,
    pii_profile: str | None = None,
    pii_model: str | None = None,
    pii_locale: str | None = None,
    pii_model_dir: Path | None = None,
    pii_gpu_id: str | None = None,
    pii_gpu_memory_mib: int | None = None,
    pii_cpu_threads: int | None = None,
) -> None:
    """Upgrade the running Fadenstack installation in place.

    Creates a backup, refreshes configuration (preserving secrets),
    rebuilds container images, and performs a rolling restart with
    a health gate. Then fetches the runtime images this release pins, which
    machines download from this server.
    """
    console.print("\n[bold magenta]fadenstack — Upgrade[/bold magenta]\n")

    cfg = load_config()
    accept_preview(cfg, yes=yes, dry_run=dry_run)

    if not cfg.install_dir:
        error(
            "No install directory configured.\n"
            "  Run 'faden deploy' first, or set install_dir in faden.yaml."
        )
        sys.exit(1)

    shared_dir = cfg.install_path
    compose_file = shared_dir / cfg.compose_file
    if not compose_file.exists():
        error(f"Compose file not found: {compose_file}")
        sys.exit(1)

    env_path = shared_dir / ".env"

    # An install made from the published images moves to this CLI's release;
    # a source checkout rebuilds from its own code.
    release = installed_release(shared_dir)
    if release is not None and _older(__version__, release):
        error(
            f"This CLI ({__version__}) is older than the install ({release}).\n"
            "  Its database has already been migrated past this release; going back is a restore:\n"
            "    faden restore <install_dir>/backups/<time>\n"
            "  To upgrade, install the newer CLI first: pip install -U fadenstack"
        )
        sys.exit(1)
    # Some releases cannot be skipped (a data migration the next one builds on): the feed says which.
    if release is not None and _older(release, __version__):
        first = _required_first(release)
        if first is not None:
            from faden_cli.core.release_feed import cli_install_command  # noqa: PLC0415
            from faden_cli.core.update_check import installer  # noqa: PLC0415

            error(
                f"{release} cannot upgrade straight to {__version__}: {first} has to come first.\n"
                f"    {cli_install_command(installer(), first, latest=False)}\n"
                "    faden upgrade\n"
                f"  Then install {__version__} again and run faden upgrade once more."
            )
            sys.exit(1)

    # Build compose file list (include GPU overlay if present)
    from faden_cli.core.compose import has_nvidia_gpu  # noqa: PLC0415

    compose_files: list[Path] = [compose_file]
    gpu_overlay = shared_dir / "docker-compose.gpu.yaml"
    if has_nvidia_gpu() and gpu_overlay.exists():
        compose_files.append(gpu_overlay)

    # Modules on by default that this install does not run yet (provenance): the upgrade switches them on,
    # unless an administrator switched them off (faden module disable, recorded in faden.yaml).
    from faden_cli.commands.module import default_modules  # noqa: PLC0415

    switching_on = default_modules(cfg)
    profiles = sorted({*(cfg.profiles or []), *(MODULES[name].profile for name in switching_on)})
    if any(v is not None for v in (pii_profile, pii_model, pii_locale)) and "pii" not in profiles:
        raise click.UsageError("PII options require the enabled pii module")

    ctx = ComposeContext(
        compose_files=compose_files,
        env_file=env_path if env_path.exists() else None,
        project_dir=shared_dir,
        profiles=profiles,
    )

    # A key that seals stored data and is gone from .env stops the upgrade here, before any question, compose
    # command or change: a made-up one would leave that data closed (env_gen.lost_data_keys).
    if env_path.exists():
        from faden_cli.core.env_gen import DataKeysLost, lost_data_keys  # noqa: PLC0415

        lost = lost_data_keys(read_env_file(env_path), profiles=list(cfg.profiles))
        if lost:
            error(str(DataKeysLost(env_path, lost)))
            sys.exit(1)
        # Loki would not start after the upgrade, or would keep every log for ever: said before anything changes.
        from faden_cli.commands.deploy import log_retention_problem  # noqa: PLC0415

        if problem := log_retention_problem(read_env_file(env_path)):
            error(f"{problem} Set it in .env, then run `faden upgrade` again.")
            sys.exit(1)

    # ── Dry-run summary ───────────────────────────────────────
    if dry_run:
        console.print("[bold]Dry-run — no changes will be made.[/bold]\n")
        console.print(f"  Install directory: {shared_dir}")
        console.print(f"  Compose file:      {compose_file.name}")
        console.print(f"  Profiles:          {', '.join(profiles) or '(none)'}")
        if switching_on:
            console.print(f"  Switched on:       {', '.join(switching_on)} (on by default)")
        console.print(f"  Backup:            {'skip' if no_backup else backup_dir}")
        if release is not None:
            console.print(f"  Release:           {release} -> {__version__} (pull published images)")
            newer = _newer_than_cli()
            if newer:
                console.print(f"  [yellow]Newer release:     {newer}[/yellow]")
        else:
            console.print(f"  Build images:      {'skip' if no_build else 'yes'}")
        console.print(f"  Build cache:       {'no' if no_cache else 'yes'}")
        console.print(f"  Runtime images:    {runtime_images or cfg.runtime_images} (for machines)")
        if "pii" in profiles:
            from faden_cli.core.pii_catalog import catalog, model_for_backend, resolve

            current = read_env_file(env_path)
            backend = current.get("FADEN_PII_BACKEND", "presidio")
            if pii_profile == "legacy":
                if pii_model or pii_locale:
                    raise click.UsageError("Legacy PII cannot use a neural model or locale pack")
                console.print("  PII detector: presidio-legacy; language: en; mode: cpu.")
            elif backend != "presidio" or pii_model or pii_locale or (pii_profile and pii_profile != "legacy"):
                try:
                    model_choice = pii_model or current.get("FADEN_PII_MODEL_ID") or (model_for_backend(backend) if backend != "presidio" else "auto")
                    if pii_profile == "cpu" and not pii_model and not current.get("FADEN_PII_MODEL_ID") and backend == "gliner2":
                        model_choice = "patronus-onnx-v1"
                    selected, entry, _ = resolve(
                        model_choice,
                        pii_locale or current.get("FADEN_PII_LOCALE_PACK") or catalog()["default_locale"],
                        pii_profile or current.get("FADEN_PII_EXECUTION_PROFILE", "cpu"),
                    )
                except (ValueError, StopIteration) as exc:
                    raise click.ClickException(str(exc)) from exc
                console.print(f"  PII detector: {selected}; revision: {entry['revision']}; locale: {pii_locale or current.get('FADEN_PII_LOCALE_PACK') or catalog()['default_locale']}.")
            console.print("  PII: compatibility/mode selection runs before image changes; -y keeps a compatible mode. No model download or prompt in dry-run.")
        # The one thing a dry run does: the key check of the step below, which pulls images and only reads.
        if not key_precheck(ctx, release, start_postgres=False).ok:
            sys.exit(1)
        return

    # ── Confirm ───────────────────────────────────────────────
    if not yes:
        click.confirm("Proceed with upgrade?", default=True, abort=True)

    step = 0

    # ── 1. Pre-flight checks ─────────────────────────────────
    if not skip_doctor:
        step += 1
        console.print(f"\n[bold cyan]Step {step}: Pre-flight checks…[/bold cyan]")

        docker = detect_docker()
        if not docker.ok:
            error("Docker is not available or the daemon is not running.")
            if docker.error:
                error(f"  {docker.error}")
            sys.exit(1)
        success(
            f"Docker {docker.version}, "
            f"Compose {docker.compose_version}, "
            f"daemon running"
        )
    else:
        console.print("\n[dim]Skipping pre-flight checks (--skip-doctor).[/dim]")

    # The keys against the stored data, with this release's images, before anything changes (not skipped by
    # --skip-doctor): data no kept key opens would otherwise fail the upgrade at its end, where going back
    # brings back the same keys.
    step += 1
    console.print(f"\n[bold cyan]Step {step}: Key check…[/bold cyan]")
    precheck = key_precheck(ctx, release, start_postgres=True)
    if not precheck.ok:
        sys.exit(1)

    # The compose file has no fallback for its passwords, keys and tokens any
    # more, and every compose command stops on one missing -- the checks and
    # the backup's too. So an older .env gets them first.
    if env_path.exists():
        from faden_cli.core.env_gen import fill_required_env  # noqa: PLC0415

        for note in fill_required_env(env_path, profiles=list(cfg.profiles)):
            warning(note)

    # Before the backup and the builds, not after: compose cannot replace a
    # container it did not create, and the restart would stop on it.
    from faden_cli.core.compose import foreign_containers  # noqa: PLC0415

    foreign = foreign_containers(ctx)
    if foreign:
        error(
            "These containers have names this installation uses, but it did not create them,\n"
            "  so it cannot replace them:\n"
            + "".join(
                f"    {name}  (made by {f'compose project {owner}' if owner else 'docker run'})\n"
                for name, owner in foreign
            )
            + "  Remove them -- their data volumes stay -- and run the upgrade again:\n"
            f"    docker rm -f {' '.join(name for name, _ in foreign)}"
        )
        sys.exit(1)

    # The backup key, before the backup: the upgrade's backup is what going back restores, and it is encrypted.
    # Unattended, its recovery key stays on the server with a warning (core/backup_key.upgrade_step).
    from faden_cli.core import backup_key  # noqa: PLC0415

    backup_key.upgrade_step(env_path.parent, yes=yes)

    # ── 2. Pre-upgrade backup ─────────────────────────────────
    pre_upgrade_backup: Path | None = None
    if not no_backup:
        step += 1
        console.print(f"\n[bold cyan]Step {step}: Pre-upgrade backup…[/bold cyan]")

        backup_path = Path(backup_dir)
        if not backup_path.is_absolute():
            backup_path = shared_dir / backup_path

        result = create_backup(ctx, output_dir=backup_path, kind="upgrade")
        if not result.ok:
            for msg in result.errors:
                error(msg)
            error("Backup failed — aborting upgrade. Fix the issue or use --no-backup.")
            sys.exit(1)
        pre_upgrade_backup = result.backup_dir
        success(f"Backup created: {result.backup_dir}")
    else:
        console.print("\n[dim]Skipping backup (--no-backup).[/dim]")
    going_back = going_back_steps(release, pre_upgrade_backup, shared_dir)

    # ── 3. Refresh .env (preserve secrets) ────────────────────
    step += 1
    console.print(f"\n[bold cyan]Step {step}: Refreshing environment…[/bold cyan]")

    if release is not None:
        changed = unpack(shared_dir)
        success(f"Deployment files for release {__version__} ({len(changed)} changed).")

    # The modules on by default this install did not run (see switching_on above): their profile in
    # faden.yaml, their switches and secrets in .env.
    if switching_on:
        cfg.profiles = profiles
        save_config(cfg)
        if env_path.exists():
            set_module_env(env_path, enable=switching_on)
        for name in switching_on:
            info(f"Switched on {name}: on by default (faden module disable {name} switches it off).")

    logins = None  # Grafana, RabbitMQ and Langfuse sharing one password (core/own_logins.py)
    if env_path.exists():
        # What the install has wins; a new release only adds what it
        # introduced. Rewritten from the defaults with just the secrets kept,
        # every upgrade dropped what deploy and the operator had set --
        # HF_CACHE_DIR (the host's model cache), the admin name synced to
        # Grafana, ports -- and the services came back without them.
        env_vars = default_env_vars(profiles=list(cfg.profiles))
        env_vars.update(read_env_file(env_path))
        write_env_file(env_path, env_vars)
        from faden_cli.commands.deploy import pin_release, record_installer  # noqa: PLC0415

        if release is not None:
            pin_release(env_path)
        else:
            record_installer(env_path, shared_dir)
        success(".env refreshed (existing settings kept).")
        # Deleted chats are erased after a retention from this release on: asked once. Chats deleted
        # before count from the upgrade (gateway migration d3l3t3d4t), so none is erased sooner.
        from faden_cli.core.chat_retention import ask_retention  # noqa: PLC0415

        retention_days = ask_retention(
            env_path, days=chat_retention_days, yes=yes, heading="Deleted chats…",
        )
        # Sized again, as deploy does: what ``faden tune`` last chose.
        from faden_cli.core.tune import tune_env  # noqa: PLC0415

        if "pii" in profiles:
            from faden_cli.core.pii_runtime import deploy_step as configure_pii

            try:
                configure_pii(env_path, requested=pii_profile, model_dir=pii_model_dir,
                              model=pii_model, locale=pii_locale,
                              gpu_id=pii_gpu_id, gpu_mib=pii_gpu_memory_mib or int(env_vars.get("FADEN_PII_GPU_MEMORY_MIB") or 4096),
                              threads=pii_cpu_threads, yes=yes, published=release is not None, upgrade=True)
            except (ValueError, OSError) as exc:
                raise click.ClickException(str(exc)) from exc
        tune_env(env_path)
        # RabbitMQ makes its users from definitions.json on every start; the
        # services log in with the passwords in .env. Written only by deploy,
        # the file kept an older install's passwords, and after an upgrade
        # the gateway and backend were refused ("invalid credentials").
        from faden_cli.commands.deploy import _regenerate_rmq_definitions  # noqa: PLC0415
        from faden_cli.core import own_logins  # noqa: PLC0415

        # Where Grafana, RabbitMQ's management and Langfuse share one password (an install set up with 0.4.2 or
        # 0.4.3 gave them the console's), RabbitMQ's own goes into .env before definitions.json is written.
        logins = own_logins.before_restart(env_path)
        _regenerate_rmq_definitions(shared_dir, read_env_file(env_path), cfg.profiles)
        success("RabbitMQ users written from .env.")
    else:
        warning("No .env file found — skipping env refresh.")

    # .env, the saved credentials and the install's backups, readable by this user only -- an install
    # made before kept them readable by every local user. (A --backup-dir of the operator's keeps its
    # mode; the backup written into it is private.)
    from faden_cli.core.private_files import secure_install  # noqa: PLC0415

    secure_install(shared_dir)

    # The authority machines keep for when HTTPS is switched on (faden tls):
    # made while they can still fetch it over plain HTTP.
    from faden_cli.core import tls as edge_tls  # noqa: PLC0415

    try:
        ca_public, ca_created = edge_tls.ensure_ca(shared_dir)
    except edge_tls.TlsError as exc:
        warning(str(exc))
    else:
        if ca_created:
            success(f"Certificate authority for the machines made: {ca_public}")
    # The provenance engine's keys: what an older .env lacks, and a signer issued again when it is due
    # (fewer than 30 days left, or issued by an authority the install no longer uses).
    from faden_cli.core.provenance_keys import ensure_step as provenance_keys_step  # noqa: PLC0415

    provenance_keys_step(shared_dir, env_path)
    from faden_cli.commands.tls import refresh_edge_info  # noqa: PLC0415

    refresh_edge_info(shared_dir)
    # Add-ons' steps (registry.extend_install_hooks): their settings, secrets, registry login.
    from faden_cli.core.registry import run_install_hooks  # noqa: PLC0415

    run_install_hooks(shared_dir)

    # ── 4. Images ─────────────────────────────────────────────
    if release is not None:
        step += 1
        console.print(f"\n[bold cyan]Step {step}: Pulling release {__version__}…[/bold cyan]")
        from faden_cli.core.compose import pull as compose_pull  # noqa: PLC0415

        rc = compose_pull(ctx)
        if rc != 0:
            error("Could not pull this release's images; nothing was restarted.")
            sys.exit(rc)
        success("Images pulled.")
    elif not no_build:
        step += 1
        console.print(f"\n[bold cyan]Step {step}: Building container images…[/bold cyan]")
        console.print("[dim]This may take several minutes.[/dim]")

        pull_base_images()

        info("Building platform base image…")
        rc = build_base_image(ctx, no_cache=no_cache)
        if rc != 0:
            warning("Base image build failed — service builds may fail.")
        else:
            success("Base image built.")

        rc = compose_build(ctx, no_cache=no_cache)
        installation.record_build(shared_dir, complete=rc == 0)
        if rc != 0:
            warning("Some images failed to build. Continuing with available images.")
        else:
            success("All images built successfully.")
    else:
        console.print("\n[dim]Skipping image build (--no-build).[/dim]")

    # ── 5. Rolling restart ────────────────────────────────────
    # Behind the maintenance page, from here until the backend is healthy:
    # users see "being updated" rather than a gateway error, and an open
    # console reloads into that page and comes back by itself afterwards.
    # Lifted however this ends -- a failed upgrade is better reached.
    from faden_cli.core import maintenance  # noqa: PLC0415

    with maintenance.during(shared_dir, reason="upgrade"):
        step = _restart_and_check(
            ctx, shared_dir, env_path, step, going_back=going_back, prechecked=precheck.checked,
            backed_up=pre_upgrade_backup is not None,
        )

    # Grafana's and Langfuse's own passwords, now that both run on the new images.
    if logins is not None:
        own_logins.after_restart(env_path, logins)

    # ── 7. Runtime images ─────────────────────────────────────
    # After the restart, not before it: the service images are what the
    # upgrade waits on, and a runtime image is several gigabytes that only
    # matters once a machine starts a cluster.
    step += 1
    console.print(f"\n[bold cyan]Step {step}: Runtime images for machines…[/bold cyan]")
    from faden_cli.commands.runtime_images import run_step  # noqa: PLC0415

    run_step(cfg, value=runtime_images)

    # ── Chats stored in plain text: sealed now that the gateway has its key (an install from before
    # 2 October 2026 stored them so). While the platform is in use; a warning, never an abort.
    from faden_cli.core.sealing import seal_and_report  # noqa: PLC0415

    seal_and_report()
    if env_path.exists():
        from faden_cli.core.chat_retention import apply_retention, ask_retention  # noqa: PLC0415

        apply_retention(ask_retention(env_path, days=chat_retention_days, yes=True, heading=""))
    # The backup key was made before the backup; a recovery key still on the server is said again at the end.
    if note := backup_key.reminder(env_path.parent):
        warning(note)

    # ── Done ──────────────────────────────────────────────────
    from faden_cli.core.backend_tool import record_event  # noqa: PLC0415

    record_event("system.upgrade", "install", __version__)
    console.print()
    success("Upgrade complete.")


def going_back_steps(release: str | None, backup: Path | None, install: Path) -> str:
    """What to run to go back to the release before this upgrade: its backup restored, then the older faden.

    A restore never unpacks files: it puts back the backup's ``.env``, which pins the older release's images,
    and starts them with the deployment files this upgrade wrote. This faden's restore does it, and also
    names the backup's release in the install's marker (``.faden-release``); a restore by a faden from before
    0.7.3 left the marker naming this release, and that faden's ``upgrade`` and ``deploy`` then refused the
    install as newer than themselves. So this faden restores first, then the older faden is installed, and its
    ``faden deploy`` brings back that release's deployment files. The upgrade's backup is encrypted: the
    restore uses the recovery key still on this server, or asks for it.
    """
    from faden_cli.core.release_feed import cli_install_command  # noqa: PLC0415
    from faden_cli.core.update_check import installer  # noqa: PLC0415

    if backup is not None:
        restore = f"faden restore {backup}"
    else:
        restore = (
            f"faden restore {install / 'backups'}/<the newest backup before this upgrade>"
            "   (--no-backup: none was taken)"
        )
    if release:
        then = cli_install_command(installer(), release, latest=False)
        return (
            f"  To go back to {release}, restore the upgrade's backup with this faden, then install {release}'s\n"
            f"  and run its faden deploy:\n    {restore}\n    {then}\n    faden deploy\n  (Help: Upgrading, Going back)"
        )
    return (
        f"  To go back: check out the code you upgraded from, then\n    {restore}\n"
        "  (Help: Upgrading, Going back)"
    )


@dataclass(frozen=True)
class Precheck:
    """How the key check before the upgrade ended: *ok* the upgrade may go on; *checked* every service passed."""

    ok: bool
    checked: bool


def key_precheck(ctx: ComposeContext, release: str | None, *, start_postgres: bool) -> Precheck:
    """The key check before the upgrade changes anything: this release's images against the database as it is.

    Each service that holds keys (backend, gateway, MCP when on) runs its ``tools.check_keys`` once in a
    throwaway container of the image this upgrade installs (pulled when it is not here; a failed pull stops
    the upgrade, as the pull of step 4 would), with the install's ``.env``, secret files and network, its
    entrypoint replaced: no migration runs, nothing is written (``core.one_off``). A table or column the
    database does not have yet, a key the older ``.env`` has empty (the upgrade fills it) and an image without
    the check (a source checkout builds its images later, and the ones built last are used) are "not checked"
    and let the upgrade go on. Everything else fails closed, before the backup key, the backup and any file
    change: a key that does not open what it sealed (that was so before the upgrade, and going back would bring
    back the same keys), and a check that could not run at all: PostgreSQL not started, ``docker compose
    config`` failing, a tool that crashed, timed out or could not reach the database. There is no way to skip
    it. *start_postgres*: PostgreSQL is started first (not by ``--dry-run``).
    """
    from faden_cli.core import key_check, one_off  # noqa: PLC0415

    version, pull = (__version__, True) if release is not None else (None, False)
    what = f"release {__version__}'s images (pulled when not on this server)" if pull else "the images built last"
    console.print(f"  [dim]Opening the stored data with the keys in .env, in {what}; read only…[/dim]")
    # PostgreSQL reads none of the keys' files. An older .env lacks the tokens this release added, and the
    # upgrade writes them only after this check (fill_required_env).
    if start_postgres and compose_up(
        ctx, services=["postgres"], detach=True, wait=True, timeout=60, reads_keys=False,
    ) != 0:
        error(f"PostgreSQL did not start, so the keys could not be checked. Nothing was changed.\n  {_CHECK_AGAIN}")
        return Precheck(ok=False, checked=False)
    try:
        result, specs = key_check.precheck(ctx, ctx.profiles, version=version, pull=pull)
    except key_check.PullError as exc:
        error(f"{exc}. Nothing was changed: the images are needed for the key check and the upgrade.")
        return Precheck(ok=False, checked=False)
    except one_off.OneOffError as exc:
        error(f"The keys could not be checked: {key_check.redact(str(exc))}. Nothing was changed.\n  {_CHECK_AGAIN}")
        return Precheck(ok=False, checked=False)
    for line in result.unchecked:
        info(line)
    if result.failed:
        _report_unreadable(result, specs)
        return Precheck(ok=False, checked=False)
    if result.errors:
        error(
            "The keys could not be checked, so the upgrade does not start. Nothing was changed:\n"
            + "\n".join(f"    {line}" for line in result.errors) + f"\n  {_CHECK_AGAIN}"
        )
        return Precheck(ok=False, checked=False)
    checked = bool(result.passed) and len(result.passed) == len(key_check.services_for(ctx.profiles))
    if checked:
        success("The keys in .env open the stored data.")
    return Precheck(ok=True, checked=checked)


#: What to do when the key check before the upgrade could not run.
_CHECK_AGAIN = (
    "Fix what it names: is PostgreSQL running and healthy (`faden status`, `faden logs postgres`)? Then check "
    "again with `faden upgrade --dry-run`, and upgrade."
)


def _report_unreadable(result: object, specs: dict[str, object]) -> None:
    """Why the key check before the upgrade stops it: per service, key and column, with counts (never a value)."""
    from faden_cli.core import key_check  # noqa: PLC0415

    lines = list(result.failed)  # type: ignore[attr-defined]
    failing = [s for s in key_check.SERVICES if s.container in result.failing]  # type: ignore[attr-defined]
    try:
        counted = [line for found in key_check.list_unreadable(specs, failing) for line in found.lines()]  # type: ignore[arg-type]
    except key_check.ClearError as exc:
        warning(f"The values could not be counted: {exc}")
    else:
        lines = counted or lines
    error(
        "The keys in .env do not open data this install has stored. That was so already before this upgrade, "
        "which has changed nothing:\n" + "\n".join(f"    {line}" for line in lines)
        + f"\n  {key_check.REMEDY}\n  Then run `faden upgrade` again."
    )


def _fail(why: str, going_back: str) -> None:
    """The upgrade's health gate failed: say why and how to go back, exit 1."""
    error(
        f"{why}\n  The upgrade did not finish. Fix what the logs show and run `faden upgrade` again, or go "
        f"back:\n{going_back}"
    )
    sys.exit(1)


def _restart_and_check(
    ctx: ComposeContext, shared_dir: Path, env_path: Path, step: int, *, going_back: str = "", prechecked: bool = False,
    backed_up: bool = False,
) -> int:
    """Steps 5 and 6: restart on the new images, then the health gate; returns the last step's number.

    The health gate fails the upgrade (exit 1, with *going_back*): the backend not healthy, or the key check
    (core/key_check.py) finding a key that does not open the data it sealed. It used to warn and say "Upgrade
    complete" over an install that did not work, or worked with keys that no longer opened its data. Passed,
    the key check writes the key record (core/key_record.py).
    """
    step += 1
    console.print(f"\n[bold cyan]Step {step}: Rolling restart…[/bold cyan]")

    # Chat attachments an older release kept inside the gateway container, which the restart below replaces:
    # copied into the volume they now have and verified, while the old container is still there. First of
    # all, before anything is replaced (syncing the password starts Postgres, which compose may recreate): if
    # they cannot be kept, the command stops here and the old containers keep running. With FADEN_DATA_DIR set,
    # the files of the named volumes it covers are copied into its folders the same way.
    from faden_cli.core.backup import keep_company_files  # noqa: PLC0415

    keep_company_files(env_path, ctx)

    # Sync postgres password before restarting (same as deploy)
    from faden_cli.commands.deploy import _sync_postgres_password, retire_fixed_logins  # noqa: PLC0415

    _sync_postgres_password(ctx, env_path)
    # Earlier releases made two logins with fixed passwords on every install.
    retire_fixed_logins(env_path)
    # Langfuse ran on the server's own database, which backups leave out: moved into its own once, while
    # Postgres runs and before the services start on the new .env.
    from faden_cli.core.langfuse_db import move_step as move_langfuse  # noqa: PLC0415

    move_langfuse(ctx, env_path)
    # Langfuse refuses a first user without a domain such as example.com (admin@localhost, made by deploy -y)
    # and then has no user and no API key: the address is corrected before it starts on the new .env.
    from faden_cli.core.langfuse_login import correct_step, report_first_user  # noqa: PLC0415

    corrected = correct_step(env_path)
    # Langfuse's published salt and encryption key replaced, and what the key sealed sealed again, while Langfuse
    # is stopped and before it starts on the new .env; only when *backed_up* (the upgrade's backup holds them).
    from faden_cli.core.langfuse_keys import replace_step as replace_langfuse_keys  # noqa: PLC0415

    replace_langfuse_keys(ctx, env_path, backed_up=backed_up)

    # The front door first, on its own: recreated with this release's config
    # it serves the maintenance page while the rest restarts -- even on the
    # first upgrade to a release that has one. Then everything else, so it
    # is not recreated a second time (a few seconds of nothing answering).
    from faden_cli.core.compose import service_names  # noqa: PLC0415

    front = "nginx"
    names = service_names(ctx)
    if front in names:
        rc = compose_up(ctx, services=[front], no_deps=True, pull="missing", force_recreate=True)
        if rc != 0:
            warning("The front door did not restart first; it restarts with the rest.")
            names = []
    rest = [name for name in names if name != front] if front in names and names else None

    # Bring everything up (force-recreate to pick up new images)
    rc = compose_up(
        ctx, services=rest, detach=True, build=False, pull="missing",
        force_recreate=True, wait=True, timeout=HEALTHY_WITHIN,
    )
    if rc != 0:
        from faden_cli.commands.up import _not_healthy  # noqa: PLC0415

        sick = _not_healthy(ctx)
        _fail(
            f"docker compose up failed (exit code {rc})" + (f": {', '.join(sick)}." if sick else ".")
            + " See why with: faden logs <service>",
            going_back,
        )
    success("All services restarted.")
    from faden_cli.core.compose import report_inactive_modules  # noqa: PLC0415

    report_inactive_modules(ctx)
    report_first_user(env_path, wanted=corrected)

    # ClickHouse's diagnostic logs are off from this release; what they hold
    # stays until dropped (41 GB of trace_log filled one install's disk).
    from faden_cli.core.clickhouse import drop_stale_logs  # noqa: PLC0415

    try:
        dropped = drop_stale_logs(ctx)
    except RuntimeError as exc:
        warning(f"Could not clear ClickHouse's old diagnostic logs: {exc}")
    else:
        if dropped:
            success(f"Dropped ClickHouse's old diagnostic logs: {', '.join(dropped)}.")

    return _health_gate(ctx, shared_dir, env_path, step + 1, going_back=going_back, prechecked=prechecked)


def _health_gate(
    ctx: ComposeContext, shared_dir: Path, env_path: Path, step: int, *, going_back: str, prechecked: bool = False,
) -> int:
    """Step 6: the backend healthy and the keys opening the stored data, or the upgrade fails (exit 1).

    *prechecked*: the key check before the upgrade passed for every service, so these keys opened this data then,
    and going back restores what they open. Without it, that cannot be said.
    """
    console.print(f"\n[bold cyan]Step {step}: Health check…[/bold cyan]")

    from faden_cli.core.bootstrap import wait_for_backend  # noqa: PLC0415
    from faden_cli.core.edge import console_url  # noqa: PLC0415

    backend_url = console_url(shared_dir, read_env_file(env_path) if env_path.exists() else {})

    console.print("  [dim]Waiting for backend to become healthy…[/dim]")
    if not wait_for_backend(backend_url, timeout=120, install_dir=shared_dir):
        _fail("The backend did not become healthy within 120 s. Check: faden logs backend", going_back)
    success("Backend is healthy.")
    console.print("  [dim]Checking the keys against the stored data…[/dim]")
    from faden_cli.core import key_check  # noqa: PLC0415

    checked = key_check.check_and_record(env_path, list(ctx.profiles))
    if not checked.ok:
        _fail(
            "The keys in .env do not open the data they sealed:\n"
            + "\n".join(f"    {line}" for line in checked.lines())
            + (
                "\n  The same keys opened this data before the upgrade (its first check): going back restores it."
                if prechecked
                else "\n  These keys could not be checked before the upgrade. If they did not open this data before "
                "it either, going back does not help: " + key_check.REMEDY
            ),
            going_back,
        )
    for line in checked.lines():
        warning(line)
    if checked.complete:
        success("The keys open the stored data; the key record is up to date (.faden-keys.json).")
    return step


def _older(a: str, b: str) -> bool:
    """Whether release *a* comes before release *b* (``0.3.0`` < ``0.10.0``, ``0.5.0rc1`` < ``0.5.0``)."""
    from faden_cli.core.release_feed import is_newer  # noqa: PLC0415

    return is_newer(b, a)


def _newer_than_cli() -> str | None:
    """A release newer than this CLI's, from the last update check: the upgrade would stop short of it."""
    from faden_cli.core import release_feed, update_check  # noqa: PLC0415

    cfg = load_config()
    feed = update_check.cached_feed() if update_check.enabled(cfg) else None
    if feed is None:
        return None
    found = release_feed.assess(feed, __version__, cfg.update_channel)
    commands = release_feed.upgrade_commands(update_check.installer(), found)
    if not found.update_available or found.latest is None or not commands:
        return None
    return (
        f"{found.latest.version} is out; this CLI installs {__version__}. "
        f"For the newer one first: {commands[0]}"
    )


def _required_first(installed: str) -> str | None:
    """The release *installed* has to pass through before this CLI's, when the release feed says one."""
    from faden_cli.core import release_feed, update_check  # noqa: PLC0415

    cfg = load_config()
    feed = None
    if update_check.enabled(cfg):
        try:
            feed = update_check.refresh(cfg)
        except Exception:  # offline: the last check, if any
            feed = update_check.cached_feed()
    else:
        feed = update_check.cached_feed()
    return release_feed.required_first(feed, installed, __version__) if feed is not None else None
