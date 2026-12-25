"""The deployment files the CLI carries, for installs without a source checkout.

``pip install fadenstack`` brings the compose file and everything it mounts
(packed from ``shared`` at build time, see ``hatch_build.py``).
``faden deploy`` unpacks them into an install directory and runs the
published images of the CLI's own version; ``faden upgrade`` with a newer
CLI replaces them and moves the images to the new version.

An install made this way is marked with :data:`MARKER`. Without the marker
the install is a source checkout, which builds its own images.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from importlib import resources
from importlib.resources.abc import Traversable
from pathlib import Path

from faden_cli import __version__

#: Written into an install made from the bundle: which release it runs.
MARKER = ".faden-release"
#: The marker's mode: no secret, readable like the deployment files.
MARKER_MODE = 0o644

#: Where ``faden deploy`` puts an install when it is given no directory.
DEFAULT_INSTALL_DIR = Path.home() / "fadenstack"

#: Files an install changes for itself. The bundle's copy is only a
#: starting point: an upgrade never replaces them once they exist.
_KEPT_ON_UPGRADE = {
    # Only ever a sample; deploy writes the real one from .env.
    "rabbitmq/definitions.json.example",
}

#: Files the bundle does not carry but the compose file mounts. They must
#: exist before the first start, or Docker creates a *directory* in their place.
_STARTING_CONTENT = {
    # The backend writes the Prometheus scrape targets here at run time.
    "prometheus/targets.json": "[]\n",
}


def bundled_files() -> Traversable | None:
    """The deployment files inside the installed CLI, or ``None`` when it has none.

    A CLI run from a source checkout (``pip install -e``) has none: the
    checkout's ``shared`` is used instead.
    """
    root = resources.files("faden_cli") / "bundle" / "shared"
    return root if root.is_dir() and (root / "docker-compose.yaml").is_file() else None


def _walk(node: Traversable, prefix: str = "") -> list[tuple[str, Traversable]]:
    files: list[tuple[str, Traversable]] = []
    for child in node.iterdir():
        rel = f"{prefix}{child.name}"
        if child.is_dir():
            files.extend(_walk(child, f"{rel}/"))
        else:
            files.append((rel, child))
    return files


def installed_release(install_dir: Path) -> str | None:
    """The release an install made from the bundle runs, or ``None`` for a source checkout."""
    marker = install_dir / MARKER
    if not marker.is_file():
        return None
    try:
        return str(json.loads(marker.read_text(encoding="utf-8"))["version"])
    except (ValueError, KeyError, OSError):
        return "unknown"


def unpack(install_dir: Path) -> list[str]:
    """Put this CLI's deployment files in *install_dir*; return what was written.

    Safe on an existing install: ``.env``, backups, credentials and what the
    services generated are not in the bundle and are never touched, and the
    few bundle files an install adapts are only written when missing.
    Anything else from the bundle is replaced by this release's copy.
    """
    root = bundled_files()
    if root is None:
        msg = "This faden CLI carries no deployment files (it runs from a source checkout)."
        raise RuntimeError(msg)
    install_dir.mkdir(parents=True, exist_ok=True)
    written: list[str] = []
    for rel, source in _walk(root):
        target = install_dir / rel
        if rel in _KEPT_ON_UPGRADE and target.exists():
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        data = source.read_bytes()
        if not target.is_file() or target.read_bytes() != data:
            target.write_bytes(data)
            written.append(rel)
    # What an add-on ships (registry.extend_bundle_files), replaced like the bundle's own files.
    from faden_cli.core.registry import BUNDLE_FILES  # noqa: PLC0415

    for rel, source in BUNDLE_FILES.items():
        target = install_dir / rel
        data = Path(source).read_bytes()
        if not target.is_file() or target.read_bytes() != data:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            written.append(rel)
    for rel, content in _STARTING_CONTENT.items():
        target = install_dir / rel
        if not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
            written.append(rel)
    # The files on disk first, then the marker: it says this release's files are in place. A power loss before
    # it leaves the marker naming the release before, and the next `faden upgrade` unpacks again. The files are
    # written in place, as before: compose mounts some of them one by one, and a rename would leave a running
    # container on the old file.
    _sync(install_dir, written)
    _write_marker(install_dir, {"version": __version__, "unpacked_at": _now()})
    return written


def _now() -> str:
    return datetime.now(tz=UTC).isoformat(timespec="seconds")


def _sync(install_dir: Path, written: list[str]) -> None:
    """fsync each file *written* and each folder holding one (``private_files``)."""
    from faden_cli.core.private_files import sync_dir, sync_file  # noqa: PLC0415

    for rel in written:
        sync_file(install_dir / rel)
    for folder in sorted({(install_dir / rel).parent for rel in written}, key=lambda p: len(p.parts), reverse=True):
        sync_dir(folder)


def _write_marker(install_dir: Path, doc: dict[str, str]) -> None:
    """Write the marker durably (``private_files.write_durable``), readable like the deployment files.

    An empty marker after a power loss reads as an unknown release, and a later faden picks the releases it
    must install first from the marker.
    """
    from faden_cli.core.private_files import write_durable  # noqa: PLC0415

    write_durable(install_dir / MARKER, (json.dumps(doc) + "\n").encode("utf-8"), mode=MARKER_MODE)


def mark_release(install_dir: Path, release: str) -> None:
    """Write the marker naming *release* without unpacking anything: ``faden restore`` does.

    A restore puts back a backup's ``.env``, which names that release's images, and leaves the deployment
    files as they are. The marker then names the release the install runs, so that this release's ``faden``
    deploys and upgrades it instead of refusing it as newer than itself. Written whole or not at all.
    """
    _write_marker(install_dir, {"version": release, "restored_at": _now()})
