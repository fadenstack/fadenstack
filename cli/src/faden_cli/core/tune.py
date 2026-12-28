"""Size the services for this host and write it to ``.env``.

The one place that does it: ``faden tune`` calls it, and so do ``deploy``,
``upgrade`` and ``up --gen-env``; ``module enable`` and ``disable`` size again
with ``retune_env``. Deploy had its own copy -- the sizing baked
into a newly generated ``.env`` -- so an existing install was never sized
again, and a fix to the sizing reached no one who had deployed already.
"""

from __future__ import annotations

from pathlib import Path

from rich.table import Table

from faden_cli.core.console import console, success, warning
from faden_cli.core.env_gen import read_env_file, set_env_values, write_env_file
from faden_cli.core.sysinfo import (
    ALL_SERVICES,
    DB_SERVICES,
    DEFAULT_RESOURCE_PCT,
    MAX_MODEL_RESERVE_PCT,
    RABBIT_SERVICES,
    UNIFIED_MODEL_RESERVE_PCT,
    SystemInfo,
    TuneProfile,
    calculate_tune_profile,
    detect_system,
)

#: The CPU share ``faden tune --resource-pct`` accepts.
_PCT_MIN, _PCT_MAX = 0.1, 1.0


def _profile_of(env: dict[str, str]) -> str:
    """The profile the install was tuned with, else the one its services run in."""
    if env.get("FADEN_TUNE_PROFILE") in {"dev", "prod"}:
        return env["FADEN_TUNE_PROFILE"]
    return "dev" if env.get("FADEN_BACKEND_ENVIRONMENT") == "dev" else "prod"


#: The flag in ``.env`` that switches each optional module on.
_MODULE_FLAGS = {
    "pii": "FADEN_BACKEND_PII_ENABLED",
    "mcp": "FADEN_BACKEND_MCP_ENABLED",
    "skills": "FADEN_BACKEND_SKILLS_ENABLED",
    "provenance": "FADEN_BACKEND_PROVENANCE_ENABLED",
}


def _modules_of(env: dict[str, str]) -> frozenset[str]:
    """The optional modules the install has switched on."""
    return frozenset(m for m, flag in _MODULE_FLAGS.items() if env.get(flag, "").strip().lower() == "true")


def _resource_pct_of(env: dict[str, str]) -> float:
    try:
        pct = float(env.get("FADEN_TUNE_RESOURCE_PCT") or DEFAULT_RESOURCE_PCT)
    except ValueError:
        return DEFAULT_RESOURCE_PCT
    return pct if _PCT_MIN <= pct <= _PCT_MAX else DEFAULT_RESOURCE_PCT


def unified_memory_gpu() -> bool:
    """Whether this host has a GPU with no memory of its own (core/detect.py): its models share the host's."""
    from faden_cli.core.detect import detect_gpu  # noqa: PLC0415

    try:
        return any(device.unified_memory for device in detect_gpu().devices)
    except Exception:  # sizing never fails on an inventory question
        return False


def _model_reserve_of(env: dict[str, str]) -> float:
    """The models' share the install was tuned with; without one, ``UNIFIED_MODEL_RESERVE_PCT`` on such a host.

    On a host whose GPU uses the host's memory, the stack is sized for what the models leave, whether or not a
    machine has joined yet: the first model started next to a stack sized for all of it found too little free.
    """
    raw = (env.get("FADEN_TUNE_MODEL_RESERVE_PCT") or "").strip()
    if raw:
        try:
            pct = float(raw)
        except ValueError:
            pct = -1.0
        if 0.0 <= pct <= MAX_MODEL_RESERVE_PCT:
            return pct
    return UNIFIED_MODEL_RESERVE_PCT if unified_memory_gpu() else 0.0


def tune_env(
    env_path: Path,
    *,
    profile: str | None = None,
    resource_pct: float | None = None,
    model_reserve_pct: float | None = None,
    dry_run: bool = False,
) -> TuneProfile:
    """Size the services for this host, show it, and write it to *env_path*.

    *profile* and *resource_pct* default to what the install was last tuned
    with, so deploy and upgrade keep what ``faden tune`` chose. The rest of
    the file -- secrets included -- is kept.
    """
    env = read_env_file(env_path)
    tp = _sized(env, profile=profile, resource_pct=resource_pct, model_reserve_pct=model_reserve_pct)
    show(tp)
    if dry_run:
        console.print("[dim]Dry run — no files written.[/dim]")
        return tp
    env.update(tp.to_env_dict())
    # A Mac's budget for models means nothing on another host (an install restored there). On a Mac whose
    # Docker did not answer just now, the last figure stays.
    if not tp.system.apple_silicon:
        env.pop("FADEN_BACKEND_MODEL_MEMORY_BYTES", None)
    write_env_file(env_path, env, preserve_secrets=True)
    success(f"Scalability settings written to {env_path}")
    return tp


def _sized(
    env: dict[str, str],
    *,
    profile: str | None = None,
    resource_pct: float | None = None,
    model_reserve_pct: float | None = None,
    system: SystemInfo | None = None,
) -> TuneProfile:
    """The sizing for this host and the modules *env* has on; what is not given is as the install was last tuned."""
    return calculate_tune_profile(
        profile or _profile_of(env), system=system or detect_system(),
        resource_pct=resource_pct or _resource_pct_of(env),
        modules=_modules_of(env), pii_backend=env.get("FADEN_PII_BACKEND", "presidio"),
        model_reserve_pct=_model_reserve_of(env) if model_reserve_pct is None else model_reserve_pct,
    )


def docker_missing_on_mac(system: SystemInfo | None = None) -> bool:
    """On a Mac, Intel or Apple Silicon, whether Docker Desktop's figure is missing.

    The containers get only what its VM has.
    """
    system = system or detect_system()
    return (system.mac or system.apple_silicon) and not system.docker_ram_bytes


def retune_env(env_path: Path, system: SystemInfo | None = None) -> TuneProfile | None:
    """Size the services again after a module was switched on or off, and show what that does to the memory.

    PII switched on next to services sized without it took more memory than the host had, and nothing said so:
    the PII service was killed while it loaded, started again, and the whole server stopped answering. Only the
    sizing's own keys change; the rest of the file stays as it is.

    On a Mac the containers get only what Docker Desktop's VM has. With Docker stopped that figure is
    missing, and sizing by the whole Mac would undo what deploy sized for the VM and say everything fits:
    the sizing stays as it was (``None``), and the person is told how to size it again.
    """
    system = system or detect_system()
    if docker_missing_on_mac(system):
        warning("Docker did not answer, so the services keep their sizing. "
                "Start Docker, then run faden tune.")
        return None
    tp = _sized(read_env_file(env_path), system=system)
    show_memory(tp)
    set_env_values(env_path, tp.to_env_dict())
    return tp


def show(tp: TuneProfile) -> None:
    """The host, the settings for each service, and the database connections they add up to."""
    sys_info = tp.system
    hw_table = Table(title="Detected Hardware", show_header=False, title_style="bold cyan")
    hw_table.add_column("Metric", style="dim")
    hw_table.add_column("Value", style="bold")
    hw_table.add_row("Physical CPU cores", str(sys_info.physical_cores))
    hw_table.add_row("Logical CPU cores", str(sys_info.logical_cores))
    hw_table.add_row("Total RAM", f"{sys_info.total_ram_gb} GB")
    hw_table.add_row("Profile", tp.profile)
    if tp.profile == "prod":
        hw_table.add_row("Resource budget", f"{int(tp.resource_pct * 100)}% ({tp.budget_cores} cores)")
    console.print(hw_table)
    console.print()

    svc_table = Table(title="Computed Scalability Settings", title_style="bold cyan")
    svc_table.add_column("Service", style="bold")
    svc_table.add_column("Workers", justify="right")
    svc_table.add_column("DB Pool", justify="right")
    svc_table.add_column("DB Overflow", justify="right")
    svc_table.add_column("RMQ Pool", justify="right")
    svc_table.add_column("RMQ Channels", justify="right")
    for svc in ALL_SERVICES:
        svc_table.add_row(
            svc,
            str(tp.workers[svc]),
            str(tp.db_pool_size[svc]) if svc in DB_SERVICES else "—",
            str(tp.db_max_overflow[svc]) if svc in DB_SERVICES else "—",
            str(tp.rabbit_pool_size[svc]) if svc in RABBIT_SERVICES else "—",
            str(tp.rabbit_channel_pool_size[svc]) if svc in RABBIT_SERVICES else "—",
        )
    console.print(svc_table)

    peaks = tp.db_connections()
    console.print(
        f"Database connections at peak: {sum(peaks.values())} "
        f"({', '.join(f'{name} {n}' for name, n in peaks.items())}); "
        f"Postgres max_connections {tp.max_connections}."
    )
    console.print()
    show_memory(tp)


def show_memory(tp: TuneProfile) -> None:
    """What the sizing takes of the memory, and whether the host has it."""
    parts = tp.memory_mb()
    mem_table = Table(title="Memory (estimate)", show_header=False, title_style="bold cyan")
    mem_table.add_column("Part", style="dim")
    mem_table.add_column("MB", justify="right")
    for name, mb in parts.items():
        mem_table.add_row(name, str(mb))
    mem_table.add_row("[bold]total[/bold]", f"[bold]{sum(parts.values())}[/bold]")
    if tp.model_reserve_pct:
        mem_table.add_row(f"kept for models on this host ({round(tp.model_reserve_pct * 100)} %)", str(tp.model_reserve_mb))
    mem_table.add_row("available to Fadenstack", str(tp.memory_budget_mb))
    console.print(mem_table)
    docker_gb = round(tp.system.docker_ram_bytes / 1024**3, 1) if tp.system.docker_ram_bytes else None
    if docker_gb:
        line = f"Docker Desktop's memory limit: {docker_gb} GB (the stack runs inside it)."
        if tp.mac_model_memory_bytes is not None:
            line += f" Left for models on this Mac: {tp.mac_model_memory_bytes / 1024**3:.1f} GB."
        console.print(line)
    if tp.model_reserve_pct:
        console.print(
            f"[dim]This host's GPU uses the host's memory. Models started here should ask for no more than"
            f" {round(tp.model_reserve_pct * 100)} % of it together (their memory share in the console); change"
            f" the split with: faden tune --model-reserve-pct <0-{MAX_MODEL_RESERVE_PCT}>.[/dim]"
        )
    workers = max(tp.workers.values())
    if workers < tp.cpu_workers:
        console.print(
            f"[yellow]Workers cut from {tp.cpu_workers} to {workers} to fit "
            f"{docker_gb or tp.system.total_ram_gb} GB of memory.[/yellow]"
        )
    if tp.memory_short_mb and docker_gb:
        console.print(
            f"[bold red]Docker Desktop's limit is {tp.memory_short_mb} MB short of memory"
            f" for what is switched on.[/bold red] Raise it in Docker Desktop under Settings > Resources,"
            f" or switch modules off (faden module disable ...)."
        )
    elif tp.memory_short_mb:
        console.print(
            f"[bold red]This host is {tp.memory_short_mb} MB short of memory for what is switched on.[/bold red] "
            f"Expect swapping, and processes killed when a model downloads. Give it more memory, "
            f"or switch modules off (faden module disable ...)."
        )
    console.print()
