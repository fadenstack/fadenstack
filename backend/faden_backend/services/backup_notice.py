"""Told to administrators when the nightly backup failed, is not encrypted, or has not run.

The ``faden`` command on the server makes the backups and records each one in the audit trail
(``source: cli``): ``backup.create`` for a backup made, with its ``kind`` and the key it is encrypted to
(``encrypted_to``, none without a backup key); ``backup.failed`` for one that failed; ``backup.schedule``
when the nightly backup is switched on or off. This source reads those events and nothing else, so it says
only what was recorded:

- ``backup_nightly_failed`` (an error) while the latest nightly backup failed: no backup was made that night.
- ``backup_nightly_kept_all`` (a warning) while the latest one was made, but no older backup was rotated away
  because ``.env`` disagrees with the key record (``rotation_held``).
- ``backup_nightly_unencrypted`` (a warning) while the latest one is not encrypted: the install has no backup
  key, so the backup holds every key and database in plain form.
- ``backup_nightly_missing`` (a warning) when no nightly backup was recorded for :data:`MISSING_AFTER`
  after the last one, or after the nightly backup was switched on: the schedule stopped, the server was off,
  or the backend was down when it ran, so the record failed. Not after ``faden backup schedule --off``.

``date`` is the time of the event the notice is about (ISO 8601); the console shows its day. A failed
nightly backup clears with the next one made, the others in the same way.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from faden_backend.db.models.containers import AuditEvent
from faden_backend.services.extensions import AdminNotice

CREATED = "backup.create"
FAILED = "backup.failed"
SCHEDULE = "backup.schedule"
NIGHTLY = "nightly"
#: A nightly backup runs once a day: two days without one recorded is a missed night and some.
MISSING_AFTER = timedelta(hours=48)
#: The backup events read, newest first: enough to reach the latest nightly one past a day of manual ones.
_LOOK_BACK = 200


def _meta(event: AuditEvent) -> dict[str, Any]:
    try:
        meta = json.loads(event.metadata_json or "{}")
    except ValueError:
        return {}
    return meta if isinstance(meta, dict) else {}


async def notices(session: AsyncSession, *, now: datetime | None = None) -> list[AdminNotice]:
    """What the latest nightly backup and the schedule, as recorded, call for."""
    events = (await session.execute(
        select(AuditEvent)
        .where(AuditEvent.action.in_((CREATED, FAILED, SCHEDULE)), AuditEvent.source == "cli")
        .order_by(AuditEvent.seq.desc())
        .limit(_LOOK_BACK),
    )).scalars().all()
    nightly = next(
        (e for e in events if e.action in (CREATED, FAILED) and _meta(e).get("kind") == NIGHTLY), None,
    )
    schedule = next((e for e in events if e.action == SCHEDULE), None)
    found: list[AdminNotice] = []

    if nightly is not None:
        date = nightly.time.isoformat()
        meta = _meta(nightly)
        if nightly.action == FAILED:
            found.append(AdminNotice(code="backup_nightly_failed", severity="error", params={"date": date}))
        else:
            held = meta.get("rotation_held")
            if isinstance(held, list) and held:
                found.append(AdminNotice(
                    code="backup_nightly_kept_all", severity="warning",
                    params={"date": date, "names": ", ".join(str(name) for name in held)},
                ))
            if not meta.get("encrypted_to"):
                found.append(AdminNotice(
                    code="backup_nightly_unencrypted", severity="warning", params={"date": date},
                ))

    # Switched on, or a nightly backup recorded (also one from before the schedule was), and not off since.
    switched_on = schedule is not None and _meta(schedule).get("on") is True
    off_at = schedule.time if schedule is not None and not switched_on else None
    times = [e.time for e in (nightly, schedule if switched_on else None) if e is not None]
    last = max(times, default=None)
    overdue = last is not None and (now or datetime.now(UTC)) - last > MISSING_AFTER
    if overdue and (off_at is None or last > off_at):
        found.append(AdminNotice(
            code="backup_nightly_missing", severity="warning", params={"date": last.isoformat()},
        ))
    return found
