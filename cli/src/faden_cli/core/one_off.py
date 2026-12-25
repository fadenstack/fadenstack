"""A service's tool, run once in a throwaway container: the service's image, environment and keys, not its app.

The key check (``tools.check_keys``) and the clearing of values no key opens (``tools.clear_unreadable``) have
to run where the services cannot: before an upgrade, with the NEW release's image against the CURRENT
database (the images still running may be too old to carry the tools), and while a service will not start
(a backend that stops on a session secret it cannot open). So the CLI starts the image itself:

- what the service gets comes from ``docker compose config`` of the install's own compose file and ``.env``
  (its environment, its network, its files under ``/run/secrets``), with ``VERSION`` set to the release whose
  image is wanted;
- the entrypoint is replaced by ``python -m <tool>``: no migration runs and the app does not start;
- the container is removed when the tool ends, has a read-only root (``/tmp`` in memory), joins the install's
  network to reach PostgreSQL, and publishes no port. Its environment goes in through an owner-only file
  that is deleted afterwards, never on the command line, where every user of the server would see it.

The tools only read, except ``clear_unreadable --clear``, which the operator has confirmed.
"""

from __future__ import annotations

import contextlib
import json
import os
import secrets
import shutil
import subprocess
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from faden_cli.core.compose import ComposeContext

#: How long one tool may take (a full scan of a large chat table takes a while).
TIMEOUT = 1800
#: Set on every throwaway container, to find one left by a crash.
LABEL = "com.fadenstack.one-off"

Runner = Callable[..., subprocess.CompletedProcess[str]]


class OneOffError(RuntimeError):
    """What the throwaway container needs could not be found or made; the message says what (never a value)."""


@dataclass(frozen=True)
class Spec:
    """How a service runs, as compose would start it: what its throwaway container gets."""

    service: str
    image: str
    network: str | None
    environment: dict[str, str]
    #: (file on the host, name under /run/secrets).
    secrets: tuple[tuple[str, str], ...]


def _docker() -> str:
    docker = shutil.which("docker")
    if docker is None:
        msg = "docker not found on PATH"
        raise OneOffError(msg)
    return docker


def _tail(text: str) -> str:
    lines = [line for line in (text or "").strip().splitlines() if line.strip()]
    return lines[-1] if lines else ""


def specs(
    ctx: ComposeContext, services: list[str], *, version: str | None = None, runner: Runner | None = None,
) -> dict[str, Spec]:
    """How each of *services* runs in this install, its image that of *version* (``None``: the one ``.env`` pins).

    Services the install's compose file does not have are left out.
    """
    run = runner or subprocess.run
    env = {**os.environ, **({"VERSION": version} if version else {})}
    proc = run(
        [*ctx.base_cmd(starts=False), "config", "--format", "json"],
        capture_output=True, text=True, encoding="utf-8", errors="replace", check=False, env=env,
    )
    if proc.returncode != 0:
        msg = f"docker compose config failed: {_tail(proc.stderr or proc.stdout)}"
        raise OneOffError(msg)
    try:
        doc: dict[str, Any] = json.loads(proc.stdout)
    except ValueError as exc:
        msg = "docker compose config did not answer in JSON"
        raise OneOffError(msg) from exc
    project = str(doc.get("name") or "")
    networks = doc.get("networks") or {}
    files = doc.get("secrets") or {}
    found: dict[str, Spec] = {}
    for name in services:
        service = (doc.get("services") or {}).get(name)
        if not service:
            continue
        joined = list((service.get("networks") or {"default": None}).keys())
        network = None
        if joined:
            network = str((networks.get(joined[0]) or {}).get("name") or f"{project}_{joined[0]}")
        environment = {
            str(key): "" if value is None else str(value) for key, value in (service.get("environment") or {}).items()
        }
        mounted = tuple(
            (str(files[entry["source"]]["file"]), str(entry.get("target") or entry["source"]))
            for entry in service.get("secrets") or []
            if (files.get(entry.get("source")) or {}).get("file")
        )
        found[name] = Spec(name, str(service["image"]), network, environment, mounted)
    return found


def ensure_image(image: str, *, pull: bool, runner: Runner | None = None) -> str | None:
    """``None`` when *image* is on this server (pulled first when missing and *pull*); otherwise why it is not."""
    run = runner or subprocess.run
    docker = _docker()
    here = run([docker, "image", "inspect", image], capture_output=True, text=True, check=False)
    if here.returncode == 0:
        return None
    if not pull:
        return f"{image} is not on this server"
    pulled = run([docker, "pull", image], capture_output=True, text=True, encoding="utf-8", errors="replace",
                 check=False)
    return None if pulled.returncode == 0 else f"{image} could not be pulled: {_tail(pulled.stderr or pulled.stdout)}"


def command(spec: Spec, module: str, args: tuple[str, ...], env_file: str, name: str) -> list[str]:
    """The ``docker run`` of *module* in a throwaway container of *spec* named *name*: no entrypoint, no app."""
    cmd = [
        _docker(), "run", "--rm", "--name", name,
        "--label", f"{LABEL}={spec.service}",
        "--read-only", "--tmpfs", "/tmp",
        "--entrypoint", "python",
        "--env-file", env_file,
        "-e", "HOME=/tmp", "-e", "PYTHONDONTWRITEBYTECODE=1",
    ]
    if spec.network:
        cmd += ["--network", spec.network]
    for source, target in spec.secrets:
        cmd += ["--mount", f"type=bind,source={source},target=/run/secrets/{target},readonly"]
    return [*cmd, spec.image, "-m", module, *args]


def run(
    spec: Spec, module: str, args: tuple[str, ...] = (), *, runner: Runner | None = None, timeout: int = TIMEOUT,
) -> subprocess.CompletedProcess[str]:
    """Run ``python -m <module> <args>`` in a throwaway container of *spec*; its output, never shown to anyone.

    The container has a name of its own and is removed however this ends: a timeout or Ctrl-C ends only the
    ``docker`` client, and the container would run on. Removing it ends its connection to PostgreSQL, which
    rolls back whatever its transaction had not committed.
    """
    run_ = runner or subprocess.run
    # One KEY=VALUE per line, as `docker run --env-file` reads them: a value over lines cannot go so, and is
    # refused by name rather than left out (the tool would then run without it).
    over_lines = sorted(key for key, value in spec.environment.items() if "\n" in value or "\r" in value)
    if over_lines:
        msg = (
            f"{', '.join(over_lines)} in the environment of {spec.service} holds more than one line, which a "
            "throwaway container cannot be given; nothing was run"
        )
        raise OneOffError(msg)
    name = f"faden-oneoff-{secrets.token_hex(6)}"
    fd, env_file = tempfile.mkstemp(prefix="faden-one-off-", suffix=".env")  # owner-only (0600) on POSIX
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.writelines(f"{key}={value}\n" for key, value in spec.environment.items())
        return run_(
            command(spec, module, args, env_file, name),
            capture_output=True, text=True, encoding="utf-8", errors="replace", check=False, timeout=timeout,
        )
    finally:
        with contextlib.suppress(OSError):
            Path(env_file).unlink()
        remove(name, runner=run_)


def remove(name: str, *, runner: Runner | None = None) -> None:
    """``docker rm -f`` the throwaway container *name*; quiet when it is gone already (``--rm``)."""
    run_ = runner or subprocess.run
    with contextlib.suppress(OSError, subprocess.TimeoutExpired, OneOffError):
        run_([_docker(), "rm", "-f", name], capture_output=True, text=True, check=False, timeout=60)
