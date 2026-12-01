"""The key check: whether the keys the services hold open the data the install has stored.

Nothing checked this before: a wrong settings master key or chat key (a line lost from ``.env``, an older
``.env`` put back, a key written anew) let every service start and every health check pass, while the stored
secrets, provider keys and chats no longer opened, and the backend quietly made a new session secret. Each
service now carries a tool that opens one stored value per sealed column with the keys it holds, and says
which column did not open (``python -m faden_<service>.tools.check_keys``; never a value).

Two ways to run it:

- in the running services (``docker exec``, :func:`run`), so it checks the keys they started with: ``faden
  doctor``, ``faden up`` and ``faden deploy`` (to write the key record, ``core.key_record``), after an upgrade's
  restart (its end gate) and in ``faden restore`` before the old databases are dropped;
- in a throwaway container of an image (:func:`precheck`, ``core.one_off``): before an upgrade, with the NEW
  release's images against the CURRENT database, which the images still running may be too old to check. A
  table or column the database does not have yet is "not checked", never a failure.

The same tools list and clear, for good and only when the operator confirms it, the values no key in ``.env``
opens (``tools.clear_unreadable``, ``faden secrets clear-unreadable``).
"""

from __future__ import annotations

import json
import shutil
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from faden_cli.core import one_off

if TYPE_CHECKING:
    from faden_cli.core.compose import ComposeContext

#: How long one service's check may take.
TIMEOUT = 180


@dataclass(frozen=True)
class Checked:
    """One service whose key check runs: its container (and compose service), its tools, its compose profile."""

    container: str
    module: str
    profile: str | None = None

    @property
    def tools(self) -> str:
        """The service's tools package (``faden_backend.tools``)."""
        return self.module.rsplit(".", 1)[0]

    @property
    def clear_module(self) -> str:
        """The tool that lists and clears the values no key opens."""
        return f"{self.tools}.clear_unreadable"


SERVICES: tuple[Checked, ...] = (
    Checked("faden-backend", "faden_backend.tools.check_keys"),
    Checked("faden-gateway", "faden_gateway.tools.check_keys"),
    Checked("faden-mcp", "faden_mcp.tools.check_keys", profile="mcp"),
)


def services_for(profiles: list[str] | tuple[str, ...]) -> list[Checked]:
    """The services the install runs that hold keys (MCP only with its module on)."""
    return [s for s in SERVICES if s.profile is None or s.profile in profiles]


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
    #: Parts not checked, and why: columns the database does not have yet, a key the tool could not use.
    unchecked: list[str] = field(default_factory=list)
    #: The services with a key that does not open what it sealed (by container), for the counts.
    failing: list[str] = field(default_factory=list)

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
        found += self.unchecked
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


def _not_checked(service: str, doc: dict[str, Any]) -> list[str]:
    """The columns of one service's answer the database does not have yet."""
    columns = sorted({c for v in (doc.get("keys") or {}).values() for c in (v or {}).get("not_checked") or []})
    if not columns:
        return []
    shown = ", ".join(columns[:4]) + (f" and {len(columns) - 4} more" if len(columns) > 4 else "")  # noqa: PLR2004
    return [f"{service}: not checked, the database has no {shown} yet"]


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


def _judge(service: Checked, proc: subprocess.CompletedProcess[str], result: Result, *, before: bool) -> None:
    """Put one service's answer into *result*.

    *before* (the check before an upgrade): a key the tool refuses to use (empty in an older ``.env``, which
    the upgrade fills) and an answer that is not the tool's are "not checked", not failures; only a key that
    does not open what it sealed fails.
    """
    name = service.container
    doc = _answer(proc.stdout or "")
    if doc is not None:
        result.unchecked.extend(_not_checked(name, doc))
        if doc.get("ok") and proc.returncode == 0:
            result.passed.append(name)
        elif before and (doc.get("refused") or not any((v or {}).get("failed") for v in (doc.get("keys") or {}).values())):
            result.unchecked.append(f"{name}: not checked ({doc.get('error') or 'the tool could not run'})")
        else:
            result.failed.extend(_summary(name, doc))
            result.failing.append(name)
        return
    said = f"{proc.stderr or ''}\n{proc.stdout or ''}"
    tail = " | ".join(said.strip().splitlines()[-2:])
    if "No module named" in said and service.tools in said:
        if before:
            result.unchecked.append(f"{name}: not checked, its image has no key check")
        else:
            result.no_tool.append(name)
    elif not before and ("is not running" in said or "No such container" in said):
        result.not_running.append(name)
    elif before:
        result.unchecked.append(f"{name}: not checked, the check gave no answer (exit {proc.returncode}): {tail}")
    else:
        result.failed.append(f"{name}: the key check gave no answer (exit {proc.returncode}): {tail}")


def run(profiles: list[str] | tuple[str, ...], *, runner: Runner | None = None) -> Result:
    """Run the key check in each running service the install has (MCP only with its module on)."""
    result = Result()
    docker = shutil.which("docker")
    if docker is None:
        result.failed.append("docker not found on PATH: the keys were not checked")
        return result
    run_ = runner or subprocess.run
    for service in services_for(profiles):
        try:
            proc = run_(
                [docker, "exec", service.container, "python", "-m", service.module],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                check=False, timeout=TIMEOUT,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            result.failed.append(f"{service.container}: the key check did not run ({exc})")
            continue
        _judge(service, proc, result, before=False)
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


# ── In a throwaway container: before an upgrade, and to clear what no key opens ──


class PullError(RuntimeError):
    """An image the check needs could not be pulled; nothing was changed."""


def _one_off_specs(
    ctx: ComposeContext, services: list[Checked], *, version: str | None, pull: bool, runner: Runner | None,
) -> tuple[dict[str, one_off.Spec], list[str]]:
    """Each service's throwaway container, its image here (pulled when *pull*); the services left out, and why."""
    specs = one_off.specs(ctx, [s.container for s in services], version=version, runner=runner)
    left: list[str] = []
    for service in services:
        spec = specs.get(service.container)
        if spec is None:
            left.append(f"{service.container}: not checked, not in this install's compose file")
            continue
        why = one_off.ensure_image(spec.image, pull=pull, runner=runner)
        if why is not None:
            if pull:
                raise PullError(why)
            left.append(f"{service.container}: not checked, {why}")
            del specs[service.container]
    return specs, left


def precheck(
    ctx: ComposeContext, profiles: list[str] | tuple[str, ...], *,
    version: str | None, pull: bool, runner: Runner | None = None,
) -> tuple[Result, dict[str, one_off.Spec]]:
    """The key check in throwaway containers of *version*'s images, against the database as it is.

    For ``faden upgrade`` before it changes anything (and ``--dry-run``). *pull*: an image that is not here is
    pulled, and one that cannot be raises :class:`PullError`. Returns the result and the containers' specs,
    for :func:`list_unreadable`. PostgreSQL must be running.
    """
    services = services_for(profiles)
    specs, left = _one_off_specs(ctx, services, version=version, pull=pull, runner=runner)
    result = Result(unchecked=left)
    for service in services:
        spec = specs.get(service.container)
        if spec is None:
            continue
        try:
            proc = one_off.run(spec, service.module, runner=runner, timeout=one_off.TIMEOUT)
        except (OSError, subprocess.TimeoutExpired, one_off.OneOffError) as exc:
            result.unchecked.append(f"{service.container}: not checked, the check did not run ({exc})")
            continue
        _judge(service, proc, result, before=True)
    return result, specs


@dataclass
class Unreadable:
    """What ``tools.clear_unreadable`` found in one service: counts and column names, never a value."""

    service: str
    #: By .env key, by ``table.column``: how many stored values open with no key there is.
    counts: dict[str, dict[str, int]] = field(default_factory=dict)
    #: By ``table.column``: what clearing does to such a value.
    how: dict[str, str] = field(default_factory=dict)
    #: By ``table.column``: why a column cannot be cleared.
    cannot_clear: dict[str, str] = field(default_factory=dict)
    #: Columns an add-on seals: counted, never cleared here.
    optional: dict[str, int] = field(default_factory=dict)

    @property
    def total(self) -> int:
        """How many values the service would clear."""
        return sum(n for columns in self.counts.values() for n in columns.values())

    def lines(self) -> list[str]:
        """One line per column: service, key, column, count, what clearing does."""
        return [
            f"{self.service}: {key} does not open {n} value(s) of {column}"
            + (f" -> {self.how[column]}" if column in self.how else "")
            for key, columns in self.counts.items()
            for column, n in sorted(columns.items())
        ]


class ClearError(RuntimeError):
    """A service's tool could not list or clear; what it said (never a value)."""


def _tool(spec: one_off.Spec, module: str, args: tuple[str, ...], runner: Runner | None) -> dict[str, Any]:
    try:
        proc = one_off.run(spec, module, args, runner=runner)
    except (OSError, subprocess.TimeoutExpired, one_off.OneOffError) as exc:
        msg = f"{spec.service}: {exc}"
        raise ClearError(msg) from exc
    doc = _answer(proc.stdout or "")
    if doc is None:
        tail = " | ".join(f"{proc.stderr or ''}\n{proc.stdout or ''}".strip().splitlines()[-2:])
        msg = f"{spec.service}: {module} gave no answer (exit {proc.returncode}): {tail}"
        raise ClearError(msg)
    if not doc.get("ok") or proc.returncode != 0:
        msg = f"{spec.service}: {doc.get('error') or 'the tool failed'}"
        raise ClearError(msg)
    return doc


def list_unreadable(
    specs: dict[str, one_off.Spec], services: list[Checked], *, runner: Runner | None = None,
) -> list[Unreadable]:
    """Each service's values that no key in ``.env`` opens (read only); raises :class:`ClearError`."""
    found: list[Unreadable] = []
    for service in services:
        spec = specs.get(service.container)
        if spec is None:
            continue
        doc = _tool(spec, service.clear_module, (), runner)
        found.append(Unreadable(
            service=service.container,
            counts={k: {c: int(n) for c, n in (v or {}).items() if int(n)} for k, v in (doc.get("unreadable") or {}).items()},
            how={str(c): str(h) for c, h in (doc.get("how") or {}).items()},
            cannot_clear={str(c): str(w) for c, w in (doc.get("cannot_clear") or {}).items()},
            optional={str(c): int(n) for c, n in (doc.get("optional") or {}).items()},
        ))
    return found


def clear(spec: one_off.Spec, service: Checked, found: Unreadable, *, runner: Runner | None = None) -> dict[str, Any]:
    """Clear exactly what *found* lists in *service*, or nothing (the tool compares and rolls back)."""
    expect = json.dumps(found.counts, sort_keys=True)
    doc = _tool(spec, service.clear_module, ("--clear", "--expect", expect), runner)
    return dict(doc.get("cleared") or {})


#: What to do when the keys do not open the data, for ``faden deploy``, ``faden up`` and ``faden doctor``.
REMEDY = (
    "Put back the .env the data was sealed with: an older backup's .env.bak may hold it, and its key record says "
    "which keys it held; then `faden up`. If no backup holds it, nobody can open those values any more: "
    "`faden secrets clear-unreadable` clears them for good, after a backup (Help: Backups, The key record)."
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
