"""Clearing, for good, the stored values no key in ``.env`` opens: ``faden secrets clear-unreadable``.

Older releases could replace a key (``deploy --force-env``, ``up --env-gen``, an older ``.env`` put back), and
what was sealed with the key before stayed in the database, readable by nobody. The key check (``core.key_check``)
then fails ``faden upgrade`` before it starts, and ``faden up`` and ``faden deploy`` after; when no backup
holds the ``.env`` those values were sealed with, nothing brings them back. This module is the way on:

1. each service's ``tools.clear_unreadable`` lists, per key and column, how many values open with no key
   there is, and what clearing does to such a value (read only; in a throwaway container of this release's
   image, ``core.one_off``, so it works while a service will not start or still runs an older release);
2. the operator confirms the exact count; there is no ``-y``;
3. a backup no rotation removes (:data:`KEPT_KIND`), encrypted: the values can still come back from it if the
   right ``.env`` turns up later;
4. each tool clears exactly the values it listed, row by row, in one transaction, after comparing the counts
   (values that open stay);
5. the services restart, the key check runs again and must pass, the key record is written;
6. an audit event (severity high: who, when, what was cleared, the backup) in the backend's audit trail, and
   the same line in the backend's own log, which Loki keeps.
"""

from __future__ import annotations

import getpass
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from faden_cli.core import key_check, one_off

if TYPE_CHECKING:
    from faden_cli.core.compose import ComposeContext

#: The kind of the backup taken first: no rotation removes it (each kind is rotated on its own, and this one
#: never is). Delete it by hand once it is no longer wanted.
KEPT_KIND = "kept"
#: The audit trail's name for it.
EVENT = "secrets.clear_unreadable"
#: The services restarted afterwards: they read sealed values at start, and the backend makes a new session
#: secret when its stored one was cleared.
RESTARTED = ("faden-backend", "faden-backend-worker", "faden-gateway", "faden-mcp")


@dataclass
class Plan:
    """What would be cleared, per service, and how each throwaway container runs."""

    specs: dict[str, one_off.Spec]
    services: list[key_check.Checked]
    found: list[key_check.Unreadable] = field(default_factory=list)
    #: Services not looked at, and why.
    unchecked: list[str] = field(default_factory=list)

    @property
    def total(self) -> int:
        """How many values would be cleared."""
        return sum(found.total for found in self.found)

    def cannot_clear(self) -> list[str]:
        """Columns with values no key opens that no tool may clear, and why."""
        return [
            f"{found.service}: {column}: {why}" for found in self.found for column, why in found.cannot_clear.items()
        ]

    def lines(self) -> list[str]:
        """Per service, key and column: how many values, and what clearing does."""
        return [line for found in self.found for line in found.lines()]


def plan(
    ctx: ComposeContext, profiles: list[str] | tuple[str, ...], *,
    version: str | None, pull: bool, runner: key_check.Runner | None = None,
) -> Plan:
    """List what no key opens, in each service; raises ``key_check.PullError``, ``key_check.ClearError``."""
    services = key_check.services_for(profiles)
    specs, left = key_check._one_off_specs(ctx, services, version=version, pull=pull, runner=runner)  # noqa: SLF001
    return Plan(
        specs=specs, services=services, unchecked=left,
        found=key_check.list_unreadable(specs, services, runner=runner),
    )


def clear_all(
    found_plan: Plan, *, into: dict[str, dict[str, Any]],
    runner: key_check.Runner | None = None, say: Callable[[str], None] = print,
) -> dict[str, dict[str, Any]]:
    """Clear what *found_plan* lists, service by service, each one's counts put into *into* as it is done.

    Raises ``key_check.ClearError`` at the first service that fails: *into* then holds what the services
    before it cleared, for the audit event.
    """
    by_name = {service.container: service for service in found_plan.services}
    for found in found_plan.found:
        if not found.total:
            continue
        say(f"Clearing {found.total} value(s) in {found.service}…")
        into[found.service] = key_check.clear(
            found_plan.specs[found.service], by_name[found.service], found, runner=runner,
        )
    return into


def event(cleared: dict[str, dict[str, Any]], backup_name: str, *, failure: str | None = None) -> dict[str, Any]:
    """The audit event's metadata: who, what was cleared (counts only), the backup it can come back from.

    *failure*: why the clearing stopped before every service was done; what is listed under ``cleared`` is what
    was cleared before.
    """
    doc: dict[str, Any] = {
        "by": _who(),
        "cleared": cleared,
        "values": sum(int(n) for counts in cleared.values() for cols in counts.values() for n in cols.values()),
        "backup": backup_name,
        "outcome": "partial" if failure else "complete",
    }
    if failure:
        doc["failure"] = key_check.redact(failure)
    return doc


def log_line(metadata: dict[str, Any]) -> str:
    """The event as one JSON line for the backend's own log (and so Loki)."""
    return json.dumps({"event": EVENT, "severity": "high", "source": "cli", **metadata}, sort_keys=True)


def _who() -> str:
    try:
        return getpass.getuser()
    except Exception:  # noqa: BLE001 - no login name (a service account): say so rather than fail
        return "unknown"
