"""The allow rules the upgrade to 0.7.5 switched off: each in the audit trail once (F11).

Before 0.7.5 an ``allow`` tool rule changed nothing; since 0.7.5 it lets read and write tools run without the
tool mode's question. So the gateway's migration ``t00lru1e5`` switched every enabled ``allow`` rule off, with
``disabled_reason = 'legacy_allow'``. A migration writes no audit entry, so the backend writes one per such
rule after the upgrade (:func:`audit_pass`): which rule, its tenant and pattern, before and after, by the
system (no actor).

The closing loop runs the pass with the other audit passes, every ten minutes, until it finds nothing left to
write; one worker at a time (an advisory lock). A rule already in the trail is skipped, so each rule gets one
entry, whichever worker or restart writes it. A rule an admin switched on again keeps no ``disabled_reason``
and is not read: its change is audited when it is made. ASVS 5.0 V16.3.2: a change of a security setting is
logged.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from faden_backend.db.models.containers import AuditEvent, AuditResult
from faden_backend.services.audit import chain

log = logging.getLogger(__name__)

AUDIT_ACTION = "governance.tool_rule.legacy_allow_off"
#: The advisory lock one worker writes under at a time (``pg_try_advisory_xact_lock``).
AUDIT_LOCK = 7_536_215_075
#: Who switched the rules off, as the entry says it.
BY = "the upgrade to 0.7.5 (gateway migration t00lru1e5)"

_LEGACY_SQL = """
    SELECT id, tenant_id, name, tool_pattern, agent_id
    FROM llm_gateway_tool_rule
    WHERE disabled_reason = 'legacy_allow' AND scope = 'tenant'
    ORDER BY created_at, id
"""


class _State:
    """Whether this process found every such rule in the trail: then the pass does nothing more."""

    settled = False


def reset() -> None:
    """Read the rules again on the next pass (tests)."""
    _State.settled = False


async def audit_pass(session: AsyncSession, gw: AsyncSession) -> int:
    """Write the entry of each legacy allow rule not in the trail yet; how many were written.

    0 when another worker holds the lock, or this process found nothing left to write before. *session* is
    the backend's (the caller commits it, which frees the lock); *gw* the gateway's, read only.
    """
    if _State.settled:
        return 0
    locked = (await session.execute(
        text("SELECT pg_try_advisory_xact_lock(:lock)"), {"lock": AUDIT_LOCK},
    )).scalar_one()
    if not locked:
        return 0
    rows = (await gw.execute(text(_LEGACY_SQL))).mappings().all()
    ids = [str(row["id"]) for row in rows]
    seen = set((await session.execute(
        select(AuditEvent.target_id).where(AuditEvent.action == AUDIT_ACTION, AuditEvent.target_id.in_(ids)),
    )).scalars()) if ids else set()
    written = 0
    for row in rows:
        if str(row["id"]) not in seen:
            await chain.append(_event(row), request_session=session)
            written += 1
    _State.settled = True
    if written:
        log.info("Allow rules the upgrade switched off, audited: %d", written)
    return written


def _event(row: Any) -> chain.NewEvent:
    old = {
        "name": row["name"], "tool_pattern": row["tool_pattern"], "agent_id": row["agent_id"],
        "action": "allow", "enabled": True,
    }
    new = {**old, "enabled": False, "disabled_reason": "legacy_allow"}
    details = {"tenant_id": row["tenant_id"], "old": old, "new": new, "by": BY}
    return chain.NewEvent(
        action=AUDIT_ACTION, target_type="tool_rule", target_id=str(row["id"]), result=AuditResult.ALLOW,
        actor_id=None, metadata_json=json.dumps(details, default=str), source="system",
    )
