"""``faden status`` — show running service status."""

from __future__ import annotations

import click
from rich.table import Table

from faden_cli.core import marking
from faden_cli.core.compose import build_context_from_config
from faden_cli.core.compose import ps as compose_ps
from faden_cli.core.console import console, info, warning
from faden_cli.core.settings import FadenConfig, load_config


def _health_style(health: str) -> str:
    mapping = {
        "healthy": "[green]healthy[/green]",
        "unhealthy": "[red]unhealthy[/red]",
        "starting": "[yellow]starting[/yellow]",
    }
    return mapping.get(health.lower(), health) if health else "—"


def _state_style(state: str) -> str:
    mapping = {
        "running": "[green]running[/green]",
        "exited": "[red]exited[/red]",
        "restarting": "[yellow]restarting[/yellow]",
        "created": "[dim]created[/dim]",
        "dead": "[red]dead[/red]",
    }
    return mapping.get(state.lower(), state) if state else "—"


def _marking_line(cfg: FadenConfig, *, as_json: bool) -> None:
    """Content marking when it is off: a warning without a recorded decision, else who switched it off, when.

    With ``--json`` only the warning, on stderr, so the JSON on stdout stays as it is.
    """
    found = marking.state(cfg)
    if found is None or not found.off:
        return
    if as_json:
        if found.unrecorded:
            click.echo(f"Warning: {found.problem()}", err=True)
    elif found.unrecorded:
        warning(found.problem())
    else:
        info(found.note())


@click.command("status")
@click.option("--json", "as_json", is_flag=True, help="Output raw JSON from docker compose.")
def status_cmd(*, as_json: bool) -> None:
    """Show the status of Fadenstack services."""
    cfg = load_config()
    ctx = build_context_from_config(cfg)

    services = compose_ps(ctx)

    if as_json:
        import json

        click.echo(json.dumps([s.__dict__ for s in services], indent=2))
        _marking_line(cfg, as_json=True)
        return

    if not services:
        console.print("[dim]No running services found.[/dim]")
        _marking_line(cfg, as_json=False)
        return

    table = Table(
        title="Fadenstack Services",
        show_header=True,
        header_style="bold cyan",
    )
    table.add_column("Service", style="bold")
    table.add_column("State")
    table.add_column("Health")
    table.add_column("Ports")

    for svc in sorted(services, key=lambda s: s.service):
        table.add_row(
            svc.service,
            _state_style(svc.state),
            _health_style(svc.health),
            svc.ports or "—",
        )

    console.print(table)
    console.print(f"\n[dim]{len(services)} service(s)[/dim]")
    _marking_line(cfg, as_json=False)
