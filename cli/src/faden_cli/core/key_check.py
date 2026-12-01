"""The key check: whether the keys the services hold open the data the install has stored.

Nothing checked this before: a wrong settings master key or chat key (a line lost from ``.env``, an older
``.env`` put back, a key written anew) let every service start and every health check pass, while the stored
secrets, provider keys and chats no longer opened, and the backend quietly made a new session secret. Each
service now carries a tool that opens one stored value per sealed column with the keys it holds, and says
which column did not open (``python -m faden_<service>.tools.check_keys``; never a value).

``faden doctor`` runs it, ``faden upgrade`` runs it after its health gate (a failure fails the upgrade, with
the steps to go back), ``faden restore`` runs it before it drops the databases it replaced (a failure goes
back), and ``faden deploy`` and ``faden up`` run it to write the key record (``core.key_record``):
the record is written only from keys this check has shown to open the data.

It runs in the running containers (``docker exec``), so it checks the keys they started with.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

#: How long one service's check may take.
TIMEOUT = 180


@dataclass(frozen=True)
class Checked:
    """One service whose key check runs: its container, the tool, the compose profile it needs."""

    container: str
    module: str
    profile: str | None = None


SERVICES: tuple[Checked, ...] = (
    Checked("faden-backend", "faden_backend.tools.check_keys"),
    Checked("faden-gateway", "faden_gateway.tools.check_keys"),
    Checked("faden-mcp", "faden_mcp.tools.check_keys", profile="mcp"),
)


@dataclass
class Result:
    """What the key check found, per service: names of keys and columns, never a value."""

    #: Services whose stored data opened (or held nothing sealed).
    passed: list[str] = field(default_factory=list)
    #: One line per key that does not open what it seals, or per check that could not run.
    failed: list[str] = field(default_factory=list)
    #: Services whose image has no key check (an image older than this CLI): not checked.
    no_tool: list[str] = field(default_factory=list)
    #: Services not running: not checked.
    not_running: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        """Every service that ran the check passed, and none was left out because it is not running."""
        return not self.failed and not self.not_running

    @property
    def complete(self) -> bool:
        """Every service was checked and passed: only then may the key record be written."""
        return self.ok and not self.no_tool and bool(self.passed)

    def lines(self) -> list[str]:
        """What to tell the operator."""
        found = [*self.failed]
        found += [f"{name}: not running, so its keys were not checked" for name in self.not_running]
        found += [
            f"{name}: its image has no key check (older than this faden), so its keys were not checked"
            for name in self.no_tool
        ]
        return found


def _summary(service: str, doc: dict[str, Any]) -> list[str]:
    """The keys of one service's answer that did not open what they seal."""
    lines: list[str] = []
    for key, columns in (doc.get("keys") or {}).items():
        failed = list((columns or {}).get("failed") or [])
        if failed:
            shown = ", ".join(failed[:4]) + (f" and {len(failed) - 4} more" if len(failed) > 4 else "")  # noqa: PLR2004
            lines.append(f"{service}: {key} does not open what it sealed ({shown})")
    if not lines:
        lines.append(f"{service}: {doc.get('error') or 'the key check failed'}")
    return lines


def _answer(stdout: str) -> dict[str, Any] | None:
    """The tool's last line of JSON."""
    for raw in reversed((stdout or "").strip().splitlines()):
        line = raw.strip()
        if not line.startswith("{"):
            continue
        try:
            doc = json.loads(line)
        except ValueError:
            continue
        if isinstance(doc, dict) and "ok" in doc:
            return doc
    return None


Runner = Callable[..., subprocess.CompletedProcess[str]]


def run(profiles: list[str] | tuple[str, ...], *, runner: Runner | None = None) -> Result:
    """Run the key check in each running service the install has (MCP only with its module on)."""
    result = Result()
    docker = shutil.which("docker")
    if docker is None:
        result.failed.append("docker not found on PATH: the keys were not checked")
        return result
    run_ = runner or subprocess.run
    for service in SERVICES:
        if service.profile is not None and service.profile not in profiles:
            continue
        try:
            proc = run_(
                [docker, "exec", service.container, "python", "-m", service.module],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                check=False, timeout=TIMEOUT,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            result.failed.append(f"{service.container}: the key check did not run ({exc})")
            continue
        doc = _answer(proc.stdout or "")
        if doc is not None:
            if doc.get("ok") and proc.returncode == 0:
                result.passed.append(service.container)
            else:
                result.failed.extend(_summary(service.container, doc))
            continue
        said = f"{proc.stderr or ''}\n{proc.stdout or ''}"
        if "No module named" in said and service.module.rsplit(".", 1)[0] in said:
            result.no_tool.append(service.container)
        elif "is not running" in said or "No such container" in said:
            result.not_running.append(service.container)
        else:
            tail = " | ".join(said.strip().splitlines()[-2:])
            result.failed.append(
                f"{service.container}: the key check gave no answer (exit {proc.returncode}): {tail}"
            )
    return result


def check_and_record(
    env_path: Path, profiles: list[str] | tuple[str, ...], *, runner: Runner | None = None,
) -> Result:
    """The key check; when every service passed, the key record written again from ``.env`` as it is now."""
    from faden_cli.core import key_record  # noqa: PLC0415

    result = run(profiles, runner=runner)
    if result.complete and Path(env_path).is_file():
        key_record.save_from_env(Path(env_path))
    return result


#: What to do when the keys do not open the data, for ``faden deploy``, ``faden up`` and ``faden doctor``.
REMEDY = (
    "Put back the .env the data was sealed with: every backup holds it (.env.bak), and its key record says "
    "which "
    "keys it held. Then `faden up` (Help: Backups, The key record)."
)


def step(env_path: Path, profiles: list[str] | tuple[str, ...], *, runner: Runner | None = None) -> bool:
    """The key check as a step of ``faden deploy`` and ``faden up``, said on the console; whether it passed.

    Passed, the key record is written from ``.env``. A service whose image has no key check, or that is not
    running, is said and left unchecked; the record is then not written.
    """
    from faden_cli.core.console import error, success, warning  # noqa: PLC0415

    result = check_and_record(env_path, profiles, runner=runner)
    if result.failed:
        error("The keys in .env do not open the data they sealed:")
        for line in result.failed:
            error(f"  {line}")
        error(f"  {REMEDY}")
        return False
    for line in result.lines():
        warning(line)
    if result.complete:
        success("The keys open the stored data; the key record is up to date (.faden-keys.json).")
    return True
