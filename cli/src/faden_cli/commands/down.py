"""``faden down`` — stop Fadenstack services."""

from __future__ import annotations

import shutil
import subprocess
import sys

import click
from rich.markup import escape

from faden_cli.core.compose import build_context_from_config, down as compose_down
from faden_cli.core.console import console, success, error, info, warning
from faden_cli.core.settings import load_config

# Image prefixes that belong to the project (built from source).
_PROJECT_IMAGE_PREFIX = "ghcr.io/fadenstack/"
#: The images machines run their models in. A machine on this same host uses them (a server that is also a GPU
#: machine), and they are fetched for machines (``faden runtime-images``), not built for the stack: 10 to 35 GB each.
_MACHINE_IMAGE_PREFIXES = (f"{_PROJECT_IMAGE_PREFIX}ray-runtime-",)


def stack_images(listing: str) -> list[str]:
    """The project's images in a ``docker images`` *listing*, without the machines' runtime images."""
    return [
        image for image in (line.strip() for line in listing.splitlines())
        if image.startswith(_PROJECT_IMAGE_PREFIX) and not image.startswith(_MACHINE_IMAGE_PREFIXES)
    ]


def _remove_project_images() -> int:
    """Remove the stack's ghcr.io/fadenstack/* images, keeping the machines' runtime images. Return count removed."""
    docker = shutil.which("docker")
    if not docker:
        return 0
    result = subprocess.run(  # noqa: S603
        [docker, "images", "--format", "{{.Repository}}:{{.Tag}}",
         "--filter", f"reference={_PROJECT_IMAGE_PREFIX}*"],
        capture_output=True, text=True,
    )
    images = stack_images(result.stdout)
    if not images:
        return 0
    subprocess.run([docker, "image", "rm", "-f", *images],  # noqa: S603
                   capture_output=True, text=True)
    return len(images)


def _confirm_data_loss(*, install: str, nuke: bool, yes: bool) -> None:
    """Before anything changes: say what ``--volumes`` or ``--all`` deletes; ask unless ``-y`` was given.

    The answer defaults to no; no answer (no terminal, end of input) is no. Either way nothing changed yet.
    """
    warning(f"This deletes the data volumes of the install in {escape(install)}, among them the database, "
            "every chat, the logs and the model store. It cannot be undone. Folders set with FADEN_DATA_DIR "
            "stay. Take a backup first (`faden backup --include-volumes`; models are not in it) and copy it "
            "off the server.")
    if nuke:
        # remove_local_node_agent stops the Linux system service; an agent started another way may survive.
        warning(f"--all also removes the stack's {_PROJECT_IMAGE_PREFIX} images on this machine, so an image "
                f"built here has to be built again. The machines' runtime images ({_MACHINE_IMAGE_PREFIXES[0]}*) "
                "stay. On Linux it stops the node agent's system service (faden-agent) "
                "and removes the service and its settings file. An agent started another way can keep "
                "running: Help, Machines, Remove a machine.")
    if yes:
        console.print("  Accepted with -y.")
        return
    try:
        agreed = click.confirm("Delete the data for good?", default=False)
    except click.Abort:
        agreed = False
    if not agreed:
        error("Nothing was changed.")
        sys.exit(1)


@click.command("down")
@click.option(
    "--volumes/--no-volumes", default=False, help="Also delete the data volumes. Asks first, unless -y.",
)
@click.option("--remove-orphans/--no-remove-orphans", default=True, help="Remove containers for services not defined in the compose file.")
@click.option(
    "--all", "nuke", is_flag=True,
    help="Remove everything: containers, networks, data volumes and the stack's ghcr.io/fadenstack/ images "
    "(keeps third-party images and the machines' runtime images). Asks first, unless -y.",
)
@click.option("-y", "--yes", is_flag=True, default=False, help="Do not ask before --volumes or --all.")
def down_cmd(*, volumes: bool, remove_orphans: bool, nuke: bool, yes: bool) -> None:
    """Stop and remove Fadenstack containers and networks.

    The data volumes stay. ``--volumes`` and ``--all`` delete them, and ask first unless ``-y`` is given.
    """
    cfg = load_config()
    ctx = build_context_from_config(cfg)

    if nuke:
        volumes = True
    if volumes:
        _confirm_data_loss(install=str(cfg.install_path), nuke=nuke, yes=yes)

    console.print("[bold cyan]Stopping Fadenstack services…[/bold cyan]")

    with console.status("[bold cyan]docker compose down[/bold cyan]"):
        returncode = compose_down(
            ctx,
            volumes=volumes,
            remove_orphans=remove_orphans,
        )

    if returncode == 0:
        success("Services stopped.")
    else:
        error(f"docker compose down exited with code {returncode}.")
        sys.exit(returncode)

    if nuke:
        removed = _remove_project_images()
        if removed:
            info(f"Removed {removed} faden image(s).")
        else:
            info("No faden images to remove.")

        # Stop and remove the local node agent if present.
        from faden_cli.core.local_node import remove_local_node_agent  # noqa: PLC0415

        workspace = cfg.install_path.parent
        remove_local_node_agent(workspace=workspace)
