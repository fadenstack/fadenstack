"""The allow rules the upgrade to 0.7.5 switched off: each in the audit trail once (F11, ASVS 5.0 V16.3.2).

The gateway's migration ``t00lru1e5`` switched every enabled ``allow`` rule off (``disabled_reason``
``legacy_allow``) and wrote no audit entry. The backend's pass writes one per such rule, by the system.
``llm_gateway_tool_rule`` is made in the test database, on the test's connection, and goes with its rollback.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any, Self, cast

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from faden_backend.db.models.containers import AuditEvent
from faden_backend.services import legacy_allow_audit
from faden_backend.services.usage import config as usage_config
from faden_backend.web import lifespan
from tests.test_governance_tool_rules import RULE_TABLE


@pytest.fixture
async def gateway_db(dbsession: AsyncSession) -> AsyncIterator[AsyncSession]:
    await dbsession.execute(text(RULE_TABLE))
    legacy_allow_audit.reset()
    yield dbsession
    legacy_allow_audit.reset()


async def _rule(db: AsyncSession, pattern: str, **columns: object) -> str:
    """An ``allow`` rule as the upgrade left it; *columns* change what differs."""
    row = {"id": uuid.uuid4(), "tenant_id": "default", "name": f"Allow {pattern}", "tool_pattern": pattern,
           "action": "allow", "message": "May run.", "category": "tool_rule", "priority": 10, "enabled": False,
           "scope": "tenant", "user_id": None, "agent_id": None, "disabled_reason": "legacy_allow", **columns}
    await db.execute(text(
        "INSERT INTO llm_gateway_tool_rule (id, tenant_id, name, tool_pattern, action, message, category, priority, "
        "enabled, scope, user_id, agent_id, disabled_reason) VALUES (:id, :tenant_id, :name, :tool_pattern, "
        ":action, :message, :category, :priority, :enabled, :scope, :user_id, :agent_id, :disabled_reason)",
    ), row)
    return str(row["id"])


async def _entries(db: AsyncSession) -> list[AuditEvent]:
    return list((await db.execute(
        select(AuditEvent).where(AuditEvent.action == legacy_allow_audit.AUDIT_ACTION).order_by(AuditEvent.seq),
    )).scalars().all())


async def test_each_allow_the_upgrade_switched_off_is_audited_once(gateway_db: AsyncSession) -> None:
    """One entry per rule, by the system, with the rule before and after; none for any other rule."""
    github = await _rule(gateway_db, "mcp.github.*")
    search = await _rule(gateway_db, "web_search", agent_id="office")
    await _rule(gateway_db, "knowledge_*", enabled=True, disabled_reason=None)  # switched on again by an admin
    await _rule(gateway_db, "send_*", action="deny", enabled=True, disabled_reason=None)

    assert await legacy_allow_audit.audit_pass(gateway_db, gateway_db) == 2
    # One transaction: both rows have the same created_at, so their order is the ids'.
    entries = {e.target_id: e for e in await _entries(gateway_db)}
    assert sorted(entries) == sorted([github, search])
    first = entries[github]
    assert (first.target_type, str(first.result), first.actor_id, first.source) == (
        "tool_rule", "allow", None, "system",
    )
    details = json.loads(first.metadata_json or "{}")
    assert details["tenant_id"] == "default" and details["by"] == legacy_allow_audit.BY
    assert (details["old"]["enabled"], details["new"]["enabled"]) == (True, False)
    assert details["new"]["disabled_reason"] == "legacy_allow"
    assert details["old"]["tool_pattern"] == "mcp.github.*"
    assert json.loads(entries[search].metadata_json or "{}")["old"]["agent_id"] == "office"

    assert await legacy_allow_audit.audit_pass(gateway_db, gateway_db) == 0, "this process is done"
    legacy_allow_audit.reset()
    assert await legacy_allow_audit.audit_pass(gateway_db, gateway_db) == 0, "another start: already on file"
    assert len(await _entries(gateway_db)) == 2


async def test_a_server_without_such_rules_writes_nothing(gateway_db: AsyncSession) -> None:
    await _rule(gateway_db, "send_*", action="deny", enabled=True, disabled_reason=None)
    assert await legacy_allow_audit.audit_pass(gateway_db, gateway_db) == 0
    assert await _entries(gateway_db) == []


class _Session:
    """A session of the loop's factories: what the turn does with it."""

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        return None

    async def commit(self) -> None:
        return None


@pytest.mark.anyio
async def test_the_entries_are_written_though_closing_usage_days_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    """The pass runs apart from the usage steps: one that fails on every turn does not hold the entries back."""
    passes: list[tuple[object, object]] = []

    async def unreadable(*_args: object) -> None:
        raise RuntimeError("usage settings unreadable")

    async def audited(session: object, gw: object) -> int:
        passes.append((session, gw))
        return 0

    monkeypatch.setattr(usage_config, "read", unreadable)
    monkeypatch.setattr(legacy_allow_audit, "audit_pass", audited)
    app = cast("Any", SimpleNamespace(state=SimpleNamespace(
        db_session_factory=_Session, llm_graph_trace_session_factory=_Session,
    )))
    assert await lifespan._usage_close_turn(app) == lifespan.USAGE_CLOSE_INTERVAL_SEC  # noqa: SLF001
    assert len(passes) == 1, "the legacy allows were audited after the usage step failed"
