"""Whether the images an install runs are built for this host's processor.

Docker pulls the build of an image for the host's architecture. When an image has none, the pull fails with
"no matching manifest", and a service started from another architecture's image stops with "exec format error"
unless the host emulates it. Up to 0.7.4 Fadenstack's own images were published for linux/amd64 only, so a server on
an arm64 machine (an NVIDIA DGX Spark, for one) met both. This says it once, per image, before anything starts.
"""

from __future__ import annotations

import platform
import shutil
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from faden_cli.core.compose import ComposeContext, _run
from faden_cli.core.console import console, warning

#: ``platform.machine()`` names to Docker's architecture names.
_DOCKER_ARCH = {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64", "arm64": "arm64"}
#: Docker's architecture names to the names a binfmt_misc emulator is registered under on Linux.
_BINFMT_NAMES = {"amd64": ("x86_64", "rosetta"), "arm64": ("aarch64",)}
_BINFMT_DIR = Path("/proc/sys/fs/binfmt_misc")


def host_arch(machine: str | None = None) -> str:
    """This host's processor, as Docker names it (``amd64``, ``arm64``)."""
    name = (machine or platform.machine()).lower()
    return _DOCKER_ARCH.get(name, name)


def can_emulate(arch: str, *, system: str | None = None, binfmt_dir: Path = _BINFMT_DIR) -> bool:
    """Whether this host runs *arch* images by emulation.

    Docker Desktop (macOS, Windows) does. On Linux a binfmt_misc entry for the architecture has to be registered
    (qemu-user-static, or Rosetta in a Linux VM on a Mac).
    """
    if (system or platform.system()) != "Linux":
        return True
    try:
        entries = [p.name.lower() for p in binfmt_dir.iterdir()]
    except OSError:
        return False
    return any(token in entry for entry in entries for token in _BINFMT_NAMES.get(arch, (arch,)))


def compose_images(ctx: ComposeContext) -> list[str]:
    """The images this install's services run (active profiles only); empty when compose cannot say."""
    result = _run([*ctx.base_cmd(), "config", "--images"], capture=True)
    if result.returncode != 0:
        return []
    return sorted({line.strip() for line in (result.stdout or "").splitlines() if line.strip()})


def local_arch(image: str) -> str | None:
    """The architecture of *image* as this host holds it; ``None`` when the host does not hold it."""
    docker = shutil.which("docker")
    if not docker:
        return None
    result = subprocess.run(  # noqa: S603
        [docker, "image", "inspect", "--format", "{{.Architecture}}", image],
        capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
    )
    arch = (result.stdout or "").strip()
    return arch if result.returncode == 0 and arch else None


@dataclass(frozen=True)
class Mismatch:
    """An image the host cannot run as it is: missing (``arch`` None) or built for another processor."""

    image: str
    arch: str | None
    emulated: bool = False


def mismatches(
    images: list[str],
    host: str,
    *,
    arch_of: Callable[[str], str | None] = local_arch,
    emulates: Callable[[str], bool] = can_emulate,
) -> list[Mismatch]:
    """The images among *images* that are not on this host or not built for *host*."""
    found = []
    for image in images:
        arch = arch_of(image)
        if arch != host:
            found.append(Mismatch(image, arch, emulated=arch is not None and emulates(arch)))
    return found


def report(found: list[Mismatch], host: str) -> bool:
    """Say which images this host cannot run, and what to do; whether the services can still start."""
    if not found:
        return True
    console.print()
    for item in found:
        if item.arch is None:
            warning(
                f"{item.image}: not on this host. Its pull or build failed, or Docker has no build of it for"
                f" linux/{host}."
            )
        elif item.emulated:
            warning(f"{item.image}: built for linux/{item.arch}; this host is linux/{host} and runs it by emulation, slowly.")
        else:
            warning(f"{item.image}: built for linux/{item.arch}; this host is linux/{host} and cannot run it.")
    console.print(
        f"  [dim]Use a release whose images are published for linux/{host}, or build them on this host from a"
        " checkout of fadenstack (faden deploy --build). The provenance module's image comes from its own"
        " repository.[/dim]"
    )
    return all(item.emulated for item in found)
