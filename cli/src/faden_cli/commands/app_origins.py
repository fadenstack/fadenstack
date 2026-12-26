"""``faden app-origins`` -- the websites whose pages may connect an app to this server.

An app that runs in a page of another site, such as your own Nextcloud, can reach the server only when that
site's origin is listed. The list is the console's setting ``api.app_origins`` (Admin > Security). The backend
checks each origin as the console does and records every change in the audit trail.
"""

from __future__ import annotations

import sys

import click

from faden_cli.core.console import console, error, info, success

SETTING_KEY = "api.app_origins"
_DEFAULT_PORTS = {"https://": ":443", "http://": ":80"}


def normalise(raw: str) -> str:
    """*raw* written as a browser sends an origin: lower case, no trailing slash, no default port.

    The backend decides whether it is an exact origin; this only spares typing it in its one form.
    """
    text = raw.strip().lower()
    if text.endswith("/"):
        text = text[:-1]
    for scheme, port in _DEFAULT_PORTS.items():
        if text.startswith(scheme) and text.endswith(port):
            text = text[: -len(port)]
    return text


def _stored() -> list[str]:
    from faden_cli.core.backend_tool import run_backend_tool  # noqa: PLC0415

    outcome = run_backend_tool(["get-setting", "--key", SETTING_KEY])
    if not outcome.get("ok"):
        error(f"The list could not be read: {outcome.get('error', 'unknown error')}")
        error("  Is the backend running? (faden status)")
        sys.exit(1)
    return [p.strip() for p in str(outcome.get("value") or "").split(",") if p.strip()]


def _store(origins: list[str]) -> None:
    from faden_cli.core.backend_tool import run_backend_tool  # noqa: PLC0415

    outcome = run_backend_tool(["set-setting", "--key", SETTING_KEY, "--value", ",".join(origins)])
    if not outcome.get("ok"):
        error(f"Nothing was changed: {outcome.get('error', 'unknown error')}")
        sys.exit(1)


def _show(origins: list[str]) -> None:
    if not origins:
        info("No app websites are allowed. Apps in pages of other sites cannot connect.")
        return
    console.print("[bold]Allowed app websites[/bold]")
    for origin in origins:
        console.print(f"  {origin}")


@click.group("app-origins")
def app_origins_group() -> None:
    """The websites whose pages may connect an app to this server (Admin > Security in the console)."""


@app_origins_group.command("list")
def list_cmd() -> None:
    """Show the allowed app websites."""
    _show(_stored())


@app_origins_group.command("add")
@click.argument("origins", nargs=-1, required=True)
def add_cmd(*, origins: tuple[str, ...]) -> None:
    """Allow one or more websites, as exact origins: https://cloud.example.org (http only for localhost).

    Apps in pages of these websites can then sign in and use their agents. The console and its admin pages stay
    closed to them. Recorded in the audit trail.
    """
    current = _stored()
    added = [o for o in dict.fromkeys(normalise(o) for o in origins) if o not in current]
    if not added:
        info("Already allowed; nothing changed.")
        _show(current)
        return
    _store([*current, *added])
    success(f"Allowed: {', '.join(added)}")
    info("The server applies it within about 10 seconds.")
    _show([*current, *added])


@app_origins_group.command("remove")
@click.argument("origins", nargs=-1, required=True)
def remove_cmd(*, origins: tuple[str, ...]) -> None:
    """Stop allowing one or more websites. Recorded in the audit trail.

    The server stops answering them within about 10 seconds. A browser can keep an earlier answer for up to
    10 minutes.
    """
    current = _stored()
    gone = {normalise(o) for o in origins}
    missing = sorted(gone - set(current))
    kept = [o for o in current if o not in gone]
    if len(kept) == len(current):
        info(f"Not in the list: {', '.join(missing)}; nothing changed.")
        _show(current)
        return
    _store(kept)
    success(f"Removed: {', '.join(o for o in current if o in gone)}")
    if missing:
        info(f"Not in the list: {', '.join(missing)}")
    _show(kept)
