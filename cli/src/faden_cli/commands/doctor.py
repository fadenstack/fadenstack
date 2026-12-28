"""``faden doctor`` — diagnose the host environment.

Runs comprehensive checks on the system and reports whether all
prerequisites are satisfied for running Fadenstack.
"""

from __future__ import annotations

from pathlib import Path

import click
from rich.panel import Panel
from rich.table import Table

from faden_cli.core.console import console
from faden_cli.core.detect import (
    check_install_ports,
    full_report,
)


def _check_mark(ok: bool) -> str:
    return "[green]✓[/green]" if ok else "[red]✗[/red]"


@click.command("doctor")
@click.option("--ports/--no-ports", default=True, help="Check port availability.")
@click.pass_context
def doctor_cmd(ctx: click.Context, *, ports: bool) -> None:
    """Run system health checks and report readiness."""
    verbose = ctx.obj.get("verbose", False)

    with console.status("[bold cyan]Running diagnostics…[/bold cyan]"):
        report = full_report(check_ports=False)
        port_checks = check_install_ports(*_install_compose()) if ports else []

    # ── OS ────────────────────────────────────────────────────────
    os_info = report.os
    console.print(
        Panel(
            f"[bold]{os_info.system}[/bold] {os_info.release} — {os_info.machine}",
            title="Operating System",
            border_style="cyan",
        )
    )

    # ── RAM ───────────────────────────────────────────────────────
    ram = report.ram
    # An "8 GB" machine reports 7.5-7.8 GB once the kernel has its share;
    # the release test VM ran everything in 7 GB.
    ram_ok = ram.total_gb >= 7.0
    console.print(
        f"\n{_check_mark(ram_ok)}  RAM: [bold]{ram.total_gb:.1f} GB[/bold] total, "
        f"{ram.available_gb:.1f} GB available  "
        f"{'(8 GB recommended)' if not ram_ok else ''}"
    )

    # ── Disk ──────────────────────────────────────────────────────
    disk = report.disk
    disk_ok = disk.free_gb >= 20.0
    console.print(
        f"{_check_mark(disk_ok)}  Disk: [bold]{disk.free_gb:.1f} GB[/bold] free of "
        f"{disk.total_gb:.1f} GB  "
        f"{'(≥20 GB recommended)' if not disk_ok else ''}"
    )

    # ── Docker ────────────────────────────────────────────────────
    docker = report.docker
    docker_ver = docker.version or f'[red]not found[/red]  → {docker.install_hint}'
    console.print(
        f"\n{_check_mark(docker.installed)}  Docker: "
        f"{docker_ver}"
    )
    if docker.installed and not docker.daemon_running and docker.error:
        console.print(f"   [dim]{docker.error}[/dim]")
    compose_ver = docker.compose_version or f'[red]not found[/red]  → {docker.install_hint}'
    console.print(
        f"{_check_mark(docker.compose_installed)}  Compose: "
        f"{compose_ver}"
    )
    console.print(
        f"{_check_mark(docker.daemon_running)}  Docker daemon: "
        f"{'running' if docker.daemon_running else '[red]not running[/red]'}"
    )

    # ── GPU ───────────────────────────────────────────────────────
    # The server needs no GPU: models run on the machines added to it.
    gpu = report.gpu
    if gpu.has_gpu:
        for dev in gpu.devices:
            memory = "uses this host's memory" if dev.unified_memory else f"{dev.vram_mb} MB"
            console.print(
                f"[cyan]i[/cyan]  GPU: [bold]{dev.name}[/bold] "
                f"({memory}) -- add this server as a machine to use it"
            )
            if dev.unified_memory:
                console.print(
                    "[cyan]i[/cyan]  Models on it share the memory with the server: faden tune sizes the services"
                    " for what the models leave (--model-reserve-pct)."
                )
    else:
        console.print("[cyan]i[/cyan]  GPU: none on this server (models run on the machines you add)")

    _pii_check(gpu)

    # ── Ports ─────────────────────────────────────────────────────
    # Developer tools (git, uv, node) are `faden dev doctor`'s: a server
    # running the published images needs none of them.
    conflicts = [pc for pc in port_checks if pc.in_use and not pc.ours]
    if port_checks:
        console.print()
        port_table = Table(title="Ports this install publishes", show_header=True, header_style="bold")
        port_table.add_column("Port", justify="right")
        port_table.add_column("Service")
        port_table.add_column("Status")

        for pc in port_checks:
            if not pc.in_use:
                status = "[green]available[/green]"
            elif pc.ours:
                status = "[green]Fadenstack[/green]"
            else:
                status = "[red]in use by something else[/red]"
            port_table.add_row(str(pc.port), pc.label, status)
        console.print(port_table)
        if conflicts:
            console.print(
                "[dim]  A port held by something else stops `faden deploy`: free it, or change\n"
                "  the port (faden ports --http/--https; PROM_PORT, ... in .env).[/dim]"
            )

    # ── HTTPS ─────────────────────────────────────────────────────
    _https_check()

    # ── Release ───────────────────────────────────────────────────
    _release_check()

    # ── The keys against the stored data, the key record, the backup key ──
    keys_ok = _keys_check(docker_running=docker.daemon_running)

    # ── How long the logs in Grafana are kept ──
    logs_ok = _logs_check()

    # ── Content marking: off only with a recorded decision ──
    marking_ok = _marking_check()

    # ── Verdict ───────────────────────────────────────────────────
    all_ok = (
        docker.installed
        and docker.compose_installed
        and docker.daemon_running
        and ram_ok
        and disk_ok
        and not conflicts
        and keys_ok
        and logs_ok
        and marking_ok
    )
    console.print()
    if all_ok:
        console.print("[bold green]All core prerequisites met.[/bold green] ✨")
    else:
        console.print("[bold red]Some prerequisites are missing — see above.[/bold red]")

    console.print("[dim]Developer tools: faden dev doctor[/dim]")
    if verbose:
        console.print(f"\n[dim]Report generated with {len(port_checks)} port checks.[/dim]")


def _pii_check(gpu) -> None:
    from faden_cli.core.env_gen import read_env_file
    from faden_cli.core.pii_hardware import CPU_NOTICE, detect_support
    from faden_cli.core.sysinfo import effective_threads, pii_threads

    _, env_path = _install_compose()
    env = read_env_file(env_path) if env_path is not None and env_path.is_file() else {}
    try:
        budget = int(env.get("FADEN_PII_GPU_MEMORY_MIB") or 4096)
    except ValueError:
        budget = 4096
    support = detect_support(gpu, gpu_mib=budget)
    profile = env.get("FADEN_PII_EXECUTION_PROFILE", "cpu")
    console.print("\n[bold]Local PII[/bold]")
    if support.available:
        for device in support.devices:
            console.print(f"  Compatible GLiNER2 GPU: {device.name} ({device.uuid}), {device.free_mib} MiB free.")
        identity = env.get("FADEN_PII_GPU_ID")
        if profile.startswith("gpu-") and identity and not any(identity in (d.uuid, d.index) for d in support.devices):
            console.print("  [yellow]Configured PII GPU is unavailable; deploy/upgrade will select CPU.[/yellow]")
        console.print("  Choose an approved detector and compatible execution mode during deploy/upgrade.")
    else:
        for reason in support.reasons:
            console.print(f"  [yellow]{reason}[/yellow]")
        console.print("  PII GPU mode unavailable; deploy/upgrade falls back to CPU.")
    console.print(f"  Configured PII backend: {env.get('FADEN_PII_BACKEND', 'presidio (legacy English)')}; mode: {profile}.")
    console.print(f"  PII entity filters: {env.get('FADEN_PII_ENTITY_PROFILE', 'standard')}.")
    console.print(f"  PII Compose host RAM limit: {env.get('FADEN_PII_MEMORY_LIMIT') or '4g'}; GPU memory is separate.")
    if env.get("FADEN_PII_BACKEND", "presidio") != "presidio":
        from faden_cli.core.pii_catalog import catalog, model_for_backend, resolve

        try:
            model, entry, pack = resolve(
                env.get("FADEN_PII_MODEL_ID") or model_for_backend(env["FADEN_PII_BACKEND"]),
                env.get("FADEN_PII_LOCALE_PACK") or catalog()["default_locale"], profile,
            )
            if entry["adapter"] != env["FADEN_PII_BACKEND"] or any(
                env.get(key) and env[key] != expected for key, expected in (
                    ("FADEN_PII_MODEL_REVISION", entry["revision"]),
                    ("FADEN_PII_CATALOG_VERSION", catalog()["version"]),
                    ("FADEN_PII_RULES_VERSION", catalog()["rules_version"]),
                )
            ):
                raise ValueError("Installed identity differs from catalog")
            console.print(f"  Installed detector: {model}; revision: {env.get('FADEN_PII_MODEL_REVISION') or entry['revision']}.")
            console.print(f"  Locale pack: {env.get('FADEN_PII_LOCALE_PACK') or catalog()['default_locale']}; installed languages: {', '.join(pack['languages'])}.")
            console.print(f"  Evaluated detector languages: {', '.join(entry['languages'])}; other languages are unsupported.")
        except (ValueError, StopIteration):
            console.print("  [red]Invalid PII detector/locale/execution combination; correct it before deployment.[/red]")
    available = effective_threads()
    suggested = pii_threads(available, gpu=profile.startswith("gpu-"))
    console.print(f"  CPU availability: {available} thread(s); automatic PII thread budget: {suggested}.")
    if env.get("FADEN_PII_CPU_THREADS"):
        console.print(
            f"  Configured PII threads: {env['FADEN_PII_CPU_THREADS']} "
            f"({env.get('FADEN_PII_CPU_THREADS_MODE', 'manual')}); container CPU limits apply at startup."
        )
    console.print(f"  [yellow]{CPU_NOTICE}[/yellow]")
    _avx2_check(on_cpu=not (profile.startswith("gpu-") and support.available))
    console.print("  Compatibility is a preflight check; startup validates the actual CUDA runtime and model artifacts.")


def _avx2_check(*, on_cpu: bool) -> None:
    """Where PII runs on the CPU: a warning when the CPU hides AVX2 (a VM's generic CPU type)."""
    from faden_cli.core.pii_hardware import AVX2_NOTICE, lacks_avx2  # noqa: PLC0415

    if on_cpu and lacks_avx2():
        console.print(f"  [yellow]{AVX2_NOTICE}[/yellow]")


def _install_compose() -> tuple[Path | None, Path | None]:
    """The compose file and .env of the configured install, or of this CLI's release."""
    from faden_cli.core.bundle import bundled_files  # noqa: PLC0415
    from faden_cli.core.settings import load_config  # noqa: PLC0415

    cfg = load_config()
    if cfg.install_dir and cfg.compose_path.is_file():
        return cfg.compose_path, cfg.env_path
    bundled = bundled_files()
    if bundled is not None:
        return Path(str(bundled / "docker-compose.yaml")), None
    return None, None


def _release_check() -> None:
    """Whether a newer release is out (the release feed, read now; the last check when offline)."""
    from faden_cli import __version__  # noqa: PLC0415
    from faden_cli.core import release_feed, update_check  # noqa: PLC0415
    from faden_cli.core.settings import load_config  # noqa: PLC0415

    cfg = load_config()
    if not update_check.enabled(cfg):
        console.print(f"{_check_mark(True)}  Release: {__version__} (update check off)")
        return
    try:
        feed: release_feed.Feed | None = update_check.refresh(cfg)
    except Exception as exc:  # offline is reported, not fatal
        feed = update_check.cached_feed()
        console.print(f"[cyan]i[/cyan]  Release feed not reachable ({exc}); showing the last check")
    if feed is None:
        console.print(f"[cyan]i[/cyan]  Release: {__version__} (never checked)")
        return
    found = release_feed.assess(feed, __version__, cfg.update_channel)
    if found.unsupported:
        console.print(
            f"{_check_mark(False)}  Release: {__version__} no longer gets fixes "
            f"(since {found.supported_until})"
        )
    if not found.update_available or found.latest is None:
        if not found.unsupported:
            console.print(f"{_check_mark(True)}  Release: {__version__}, the newest")
        return
    urgent = found.severity in ("security", "critical")
    console.print(
        f"{_check_mark(not urgent)}  Release: {__version__}; {found.latest.version} is available"
        f"{f' ({found.severity})' if found.severity != 'normal' else ''}"
        " -- faden version shows how to upgrade"
    )


#: How doctor shows each state of the key record.
_RECORD_STATES = {
    "fresh": (True, "written for the .env there is"),
    "missing": (True, "none yet: `faden up` writes it once the keys open the stored data"),
    "stale": (
        True,
        (
            "written for another .env (changed outside faden): `faden up` writes it again once the keys open "
            "the stored data, and refuses if they do not"
        ),
    ),
    "unreadable": (False, "does not read: move it aside, then `faden up` writes it again"),
}


def _logs_check() -> bool:
    """How long Loki keeps the logs Grafana shows (FADEN_LOG_RETENTION_DAYS in .env); whether the value works.

    Loki reads it through the compose file (shared/loki/local-config.yaml). A value that is not a whole number
    of days stops Loki from starting, and 0 makes it keep every log for ever: both are reported.
    """
    from faden_cli.commands.deploy import log_retention_problem  # noqa: PLC0415
    from faden_cli.core.env_gen import DEPLOY_SETTINGS, read_env_file  # noqa: PLC0415

    _, env_path = _install_compose()
    if env_path is None or not env_path.is_file():
        return True
    env = read_env_file(env_path)
    if problem := log_retention_problem(env):
        console.print(f"{_check_mark(False)}  Logs: {problem} Set it, then run `faden up`.")
        return False
    days = (env.get("FADEN_LOG_RETENTION_DAYS") or "").strip() or DEPLOY_SETTINGS["FADEN_LOG_RETENTION_DAYS"]
    console.print(f"{_check_mark(True)}  Logs in Grafana: kept {days} days, then deleted for good")
    return True


def _marking_check() -> bool:
    """Content marking in the install's ``.env``, and faden.yaml's record when it is off; whether all is well.

    Off without a recorded decision fails the check and names the commands that settle it (core/marking.py).
    """
    from faden_cli.core import marking  # noqa: PLC0415
    from faden_cli.core.settings import load_config  # noqa: PLC0415

    found = marking.state(load_config())
    if found is None:
        return True
    if not found.off:
        console.print(f"{_check_mark(True)}  AI marking: switched on in .env")
    elif found.unrecorded:
        console.print(f"{_check_mark(False)}  {found.problem()}")
        return False
    else:
        console.print(f"[cyan]i[/cyan]  {found.note()}")
    return True


def _keys_check(*, docker_running: bool) -> bool:
    """The key check in the running services, the key record's state, and the backup key; whether all is well.

    Reports only: the record is written by ``faden up``, ``deploy``, ``upgrade`` and ``restore``.
    """
    from faden_cli.core import backup_key, key_check, key_record  # noqa: PLC0415
    from faden_cli.core.settings import load_config  # noqa: PLC0415

    cfg = load_config()
    if not cfg.install_dir or not cfg.env_path.is_file():
        return True
    ok = True
    state = key_record.state(cfg.env_path)
    fine, said = _RECORD_STATES[state]
    ok &= fine
    console.print(f"\n{_check_mark(fine)}  Key record ({key_record.FILE}): {said}")
    if docker_running:
        result = key_check.run(cfg.profiles)
        for line in result.failed:
            console.print(f"{_check_mark(False)}  Keys: {line}")
        if result.failed:
            console.print(f"[dim]  {key_check.REMEDY}[/dim]")
            ok = False
        for line in result.lines()[len(result.failed):]:
            console.print(f"[cyan]i[/cyan]  Keys: {line}")
        if result.passed and not result.failed:
            console.print(f"{_check_mark(True)}  Keys open the stored data: {', '.join(result.passed)}")
    note = backup_key.reminder(cfg.install_path)
    said = note or "made, its recovery key kept off this server"
    console.print(f"{_check_mark(note is None)}  Backup key: {said}")
    return ok


def _https_check() -> None:
    """HTTPS on or off, how long the certificate lasts, and whether it renews by itself."""
    from datetime import UTC, datetime  # noqa: PLC0415

    from faden_cli.commands.tls import renewal_scheduled  # noqa: PLC0415
    from faden_cli.core import tls  # noqa: PLC0415
    from faden_cli.core.settings import load_config  # noqa: PLC0415

    cfg = load_config()
    if not cfg.install_dir:
        return
    try:
        served = tls.current(Path(cfg.install_dir))
    except tls.TlsError as exc:
        console.print(f"\n{_check_mark(False)}  HTTPS: {exc}")
        return
    if served is None:
        console.print(f"\n{_check_mark(True)}  HTTPS: off (faden tls generate switches it on)")
        return
    left = (served.not_after - datetime.now(UTC)).days
    renews = renewal_scheduled() and (served.made_here or tls.source(Path(cfg.install_dir)) is not None)
    ok = left >= tls.EXPIRY_WARNING_DAYS or (renews and left > 0)
    how = "renews by itself" if renews else "renewed by hand (faden tls status)"
    console.print(
        f"\n{_check_mark(ok)}  HTTPS: on until [bold]{served.not_after:%Y-%m-%d}[/bold] ({left} days), {how}"
    )
