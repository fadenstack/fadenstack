"""Other people's app events on an agent's Activity tab: counts per kind and closed day, and the audit trail.

**Counts.** When a usage day closes (``closed.freeze_day``), the apps' events of that day (the gateway's
``agent_client_event``, by when the gateway received them, in the usage time zone) are counted per agent and
kind, with the people who sent them. A count is kept only where at least ``K_FLOOR`` (5) people sent that
kind that day (``agent_closed_event``); k is applied when it is read (:func:`load`). So a count never names
a person, a late event does not change it, and no single event, time of day or conversation of another
person reaches the tab. The viewer's own events stay listed one by one (``agents/views.py``).

**Plain http on the local network.** Each ``local_mcp.plain_http`` event (a person switched plain http on
or off for one of their local MCP servers) also goes to the audit log as a security event: who, when, the
server's origin and the new state (:func:`audit_plain_http`). The closing loop does this on each pass,
under its lock; an event is audited once, found again by its id.
"""

from __future__ import annotations

import json
import logging
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from faden_backend.db.models.containers import AuditEvent, AuditResult
from faden_backend.db.models.usage_closed import AgentClosedEvent, UsageClosedDay
from faden_backend.services.audit import chain
from faden_backend.services.usage.config import K_FLOOR

log = logging.getLogger(__name__)

PLAIN_HTTP = "local_mcp.plain_http"
#: The audit log's action for a plain-http event.
AUDIT_ACTION = "agent.local_mcp.plain_http"
#: How long after its arrival time an event may become visible (its transaction committing) and still be
#: audited: each pass reads again from this long before the newest event audited.
AUDIT_LAG = timedelta(minutes=10)
#: Events audited at most in one pass.
AUDIT_BATCH = 500


async def _has_events(gw: AsyncSession) -> bool:
    """Whether the gateway has the events table (an older gateway may not)."""
    found = await gw.execute(text("SELECT to_regclass('agent_client_event') IS NOT NULL"))
    return bool(found.scalar_one())


async def freeze(session: AsyncSession, gw: AsyncSession, day: date, zone: ZoneInfo) -> None:
    """Count *day*'s events in *zone* per agent and kind, where at least ``K_FLOOR`` people sent them."""
    if not await _has_events(gw):
        return
    found = await gw.execute(
        text("""
            SELECT agent_id, type AS kind, COUNT(DISTINCT user_id) AS people, COUNT(*) AS events
            FROM agent_client_event
            WHERE created_at >= :start AND created_at < :end
            GROUP BY agent_id, type
            HAVING COUNT(DISTINCT user_id) >= :floor
        """),
        {
            "start": datetime.combine(day, time(), zone),
            "end": datetime.combine(day + timedelta(days=1), time(), zone),
            "floor": K_FLOOR,
        },
    )
    rows = [
        {
            "day": day, "agent_id": str(row["agent_id"])[:64], "kind": str(row["kind"])[:64],
            "people": int(row["people"]), "events": int(row["events"]),
        }
        for row in found.mappings()
    ]
    if rows:
        await session.execute(pg_insert(AgentClosedEvent).on_conflict_do_nothing(), rows)


@dataclass
class EventDays:
    """An agent's event counts over a range: per day shown, each kind sent by at least k people."""

    #: Per day: ``shown``, or why it shows none (``closed_figures``' states).
    states: dict[date, str]
    counts: dict[date, dict[str, int]] = field(default_factory=dict)


async def load(session: AsyncSession, agent_id: str, states: dict[date, str], k: int) -> EventDays:
    """The counts of *agent_id* on the days *states* shows, of kinds at least *k* people sent.

    A day shown whose events were not counted when it closed (closed before they were, or not closed at
    all: before the first day of the usage figures) shows none: ``not_counted``.
    """
    from faden_backend.services.usage.closed_figures import NOT_COUNTED, SHOWN  # noqa: PLC0415

    shown = [day for day, state in states.items() if state == SHOWN]
    result = EventDays(states=dict(states))
    if not shown:
        return result
    closed_days = dict((await session.execute(
        select(UsageClosedDay.day, UsageClosedDay.events_kept).where(UsageClosedDay.day.in_(shown)),
    )).tuples().all())
    kept = {day for day, counted in closed_days.items() if counted}
    for day in shown:
        if day not in kept:
            result.states[day] = NOT_COUNTED
    rows = await session.execute(
        select(AgentClosedEvent.day, AgentClosedEvent.kind, AgentClosedEvent.events).where(
            AgentClosedEvent.agent_id == agent_id,
            AgentClosedEvent.day.in_(sorted(kept)),
            AgentClosedEvent.people >= k,
        ),
    )
    for day, kind, events in rows:
        result.counts.setdefault(day, {})[kind] = int(events)
    return result


# ── The audit trail ────────────────────────────────────────────────


#: The advisory lock one worker audits under at a time (``pg_try_advisory_xact_lock``).
AUDIT_LOCK = 7_536_215_049


async def audit_pass(session: AsyncSession, gw: AsyncSession, now: datetime) -> int:
    """One worker's audit of plain-http events under its lock (0: none, or another worker is at it).

    The closing loop runs it after the usage days of its pass are committed, so a failure here leaves them.
    """
    locked = (await session.execute(
        text("SELECT pg_try_advisory_xact_lock(:lock)"), {"lock": AUDIT_LOCK},
    )).scalar_one()
    if not locked:
        return 0
    return await audit_plain_http(session, gw, now)


async def audit_plain_http(session: AsyncSession, gw: AsyncSession, now: datetime) -> int:
    """Write each plain-http event not audited yet to the audit log; return how many were written.

    From ``AUDIT_LAG`` before the newest event audited so far (all events on the first pass), skipping the
    ones audited already. ASVS 5.0 V16.3.2: a change of a security setting is logged.
    """
    if not await _has_events(gw):
        return 0
    last = (await session.execute(
        select(AuditEvent.metadata_json).where(AuditEvent.action == AUDIT_ACTION)
        .order_by(AuditEvent.seq.desc()).limit(1),
    )).scalar_one_or_none()
    since = _received(last)
    since = since - AUDIT_LAG if since is not None else None
    seen: list[str] = []
    if since is not None:
        audited = await session.execute(
            select(AuditEvent.metadata_json)
            .where(AuditEvent.action == AUDIT_ACTION, AuditEvent.time >= since),
        )
        seen = [each for each in (_event_id(m) for m in audited.scalars()) if each]
    found = await gw.execute(
        text("""
            SELECT id, agent_id, user_id, data, occurred_at, created_at
            FROM agent_client_event
            WHERE type = :kind
              AND (CAST(:since AS TIMESTAMPTZ) IS NULL OR created_at >= :since)
              AND NOT (CAST(id AS TEXT) = ANY(CAST(:seen AS TEXT[])))
            ORDER BY created_at, id
            LIMIT :batch
        """),
        {"kind": PLAIN_HTTP, "since": since, "seen": seen, "batch": AUDIT_BATCH},
    )
    written = 0
    for row in found.mappings():
        await chain.append(_audit_event(row, now), request_session=session)
        written += 1
    if written:
        log.info("Plain-http events audited: %d", written)
    return written


def _audit_event(row: Any, now: datetime) -> chain.NewEvent:
    data = row["data"]
    if isinstance(data, str):
        data = json.loads(data)
    data = data if isinstance(data, dict) else {}
    try:
        actor: uuid.UUID | None = uuid.UUID(str(row["user_id"]))
    except ValueError:
        actor = None
    state = data.get("state")
    details: dict[str, Any] = {
        "event": str(row["id"]),
        "agent": str(row["agent_id"]),
        "source": str(data.get("source"))[:300] if data.get("source") is not None else None,
        "state": state if state in {"on", "off"} else None,
        "occurred_at": _iso(row["occurred_at"]),
        "received_at": _iso(row["created_at"]),
        "audited_at": now.isoformat(),
    }
    if actor is None:
        details["user"] = str(row["user_id"])[:128]
    return chain.NewEvent(
        action=AUDIT_ACTION,
        target_type="agent",
        target_id=str(row["agent_id"]),
        result=AuditResult.ALLOW,
        actor_id=actor,
        severity="warning" if state == "on" else "normal",
        metadata_json=json.dumps(details),
        source="system",
    )


def _iso(value: Any) -> str | None:
    return value.isoformat() if isinstance(value, datetime) else None


def _details(metadata: str | None) -> dict[str, Any]:
    try:
        found = json.loads(metadata) if metadata else {}
    except ValueError:
        return {}
    return found if isinstance(found, dict) else {}


def _event_id(metadata: str | None) -> str | None:
    found = _details(metadata).get("event")
    return str(found) if found else None


def _received(metadata: str | None) -> datetime | None:
    found = _details(metadata).get("received_at")
    try:
        return datetime.fromisoformat(found) if isinstance(found, str) else None
    except ValueError:
        return None
