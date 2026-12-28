"""Changes to how tools are allowed or classified: audited first, then committed, the outcome on file (F11).

Each change to tool rules (an admin's or a person's own), tool classes, core's defaults and accepted SDK tools
is written to the hash-chained audit trail before it is committed in the gateway's database (:func:`commit`).
When the entry cannot be written, nothing is committed: the gateway's session closes and rolls the change
back.

When the commit fails after the entry, the gateway's database is read again on a session of its own, and what
it holds decides what follows:

- the change is there (the commit reached the database, its answer was lost): the entry stands, and the
  request succeeds;
- the change is not there: a second entry, ``<action>.failed`` (result ``deny``), says so, and the request
  fails;
- the change is not there, but the commit's answer was lost (a dropped connection, a timeout), or that read
  fails too: the commit may still land, so a second entry, ``<action>.unconfirmed`` (result ``deny``,
  severity ``high``), says the outcome is not known, and the request fails.

A second entry that cannot be written is logged at error level. ASVS 5.0 V16.2.1 (complete and accurate
entries), V16.3.4 (unexpected errors are logged).
"""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal

from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from faden_backend.db.dao.audit_dao import AuditDAO
from faden_backend.db.models.containers import AuditResult

logger = logging.getLogger(__name__)

#: Reads the changed row (or marker) again, as the change would leave it; ``None`` when there is none.
ReadBack = Callable[[AsyncSession], Awaitable[dict[str, Any] | None]]
Outcome = Literal["holds", "not_made", "unknown"]


@dataclass(frozen=True, slots=True)
class Change:
    """What an audit entry says: who did what to which, and its metadata (tenant or person, old and new)."""

    actor_id: uuid.UUID
    action: str
    target_type: str
    target_id: str
    metadata: dict[str, Any]


async def entry(
    session: AsyncSession, change: Change, *, suffix: str = "", result: AuditResult = AuditResult.ALLOW,
    severity: str = "normal",
) -> None:
    """*change*'s entry in the audit trail, committed on its own (``AuditDAO.log``)."""
    await AuditDAO(session).log(
        action=f"{change.action}{suffix}", target_type=change.target_type, target_id=change.target_id,
        result=result, actor_id=change.actor_id, severity=severity,
        metadata_json=json.dumps(change.metadata, default=str),
    )


async def commit(
    db: AsyncSession, session: AsyncSession, change: Change, *, read_back: ReadBack,
    new: dict[str, Any] | None,
) -> None:
    """Write *change*'s entry, then commit *db* (the gateway's); after a failed commit, record the outcome.

    *read_back* reads the changed row again: it equals *new* (``None`` for a deletion) once the change holds.
    """
    await entry(session, change)
    try:
        await db.commit()
    except Exception as exc:
        outcome = await _outcome(db, read_back, new)
        if outcome == "not_made" and _answer_lost(exc):
            outcome = "unknown"  # the database may finish the commit after the read
        if outcome == "holds":
            logger.warning(
                "%s %s: the commit failed, yet the change holds; its entry stands", change.action,
                change.target_id, exc_info=True,
            )
            return
        logger.exception("%s %s: not committed after its audit entry (%s)", change.action, change.target_id,
                         outcome)
        suffix = ".failed" if outcome == "not_made" else ".unconfirmed"
        try:
            await entry(session, change, suffix=suffix, result=AuditResult.DENY,
                        severity="normal" if outcome == "not_made" else "high")
        except Exception:
            logger.exception("The audit entry %s%s for %s could not be written", change.action, suffix,
                             change.target_id)
        raise


def _answer_lost(exc: BaseException) -> bool:
    """Whether the commit's answer was lost (a dropped connection, a timeout), not refused by the server."""
    return isinstance(exc, OSError) or (isinstance(exc, DBAPIError) and exc.connection_invalidated)


async def _outcome(db: AsyncSession, read_back: ReadBack, new: dict[str, Any] | None) -> Outcome:
    """Whether the change holds, read on a session of its own: the failed one may be in an aborted state."""
    try:
        async with AsyncSession(db.bind, expire_on_commit=False) as fresh:
            found = await read_back(fresh)
    except Exception:
        logger.exception("Whether the change holds could not be read")
        return "unknown"
    return "holds" if found == new else "not_made"
