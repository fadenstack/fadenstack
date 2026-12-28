"""A tool mode, a tool rule or a chat's tool switch read again comes from the database (ASVS 5.0 V8.3.2).

The request session keeps a row it loaded for as long as something holds it (``expire_on_commit=False``), and
``_read_tool_policy`` reads the policy and the rules again before each round's calls. Each test holds the first
row, so a re-read without ``populate_existing`` would give its old values.
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from faden_gateway.db.dao.gateway_dao import GatewayDAO
from faden_gateway.db.models.gateway import (
    ExecutionMode,
    SessionExecutionPolicy,
    SessionToolOverride,
    ToolRule,
)
from faden_gateway.services.gateway import governance as gov


async def _changed_elsewhere(db: AsyncSession, statement: object) -> None:
    """A change as another request makes it: written to the database, not to the rows this session holds."""
    await db.execute(statement.execution_options(synchronize_session=False))  # type: ignore[attr-defined]
    await db.commit()


@pytest.mark.anyio
async def test_a_tool_mode_changed_during_a_run_is_read_again(db_session: AsyncSession) -> None:
    sid = uuid.uuid4()
    db_session.add(SessionExecutionPolicy(session_id=sid, execution_mode=ExecutionMode.SERVER_ONLY, tool_mode="auto"))
    await db_session.commit()
    dao = GatewayDAO(db_session)
    first = await dao.get_session_execution_policy(sid)
    assert first is not None
    assert first.tool_mode == "auto"

    await _changed_elsewhere(db_session, update(SessionExecutionPolicy).where(
        SessionExecutionPolicy.session_id == sid).values(tool_mode="read_only"))

    again = await dao.get_session_execution_policy(sid)
    assert again is not None
    assert again.tool_mode == "read_only"


@pytest.mark.anyio
async def test_a_rule_turned_to_deny_during_a_run_is_read_again(db_session: AsyncSession) -> None:
    tenant = f"t-{uuid.uuid4().hex[:8]}"
    rule = ToolRule(tenant_id=tenant, name="shell", tool_pattern="run_shell", action="allow", message="Not here.",
                    category="tool_rule", priority=1, enabled=True)
    db_session.add(rule)
    await db_session.commit()
    rules = gov.ToolRules()  # no cache: read whenever calls are checked
    assert [r.action for r in await rules.for_tenant(db_session, tenant)] == ["allow"]

    await _changed_elsewhere(db_session, update(ToolRule).where(ToolRule.id == rule.id).values(action="deny"))

    assert [r.action for r in await rules.for_tenant(db_session, tenant)] == ["deny"]


@pytest.mark.anyio
async def test_a_chat_tool_switched_off_during_a_run_is_read_again(db_session: AsyncSession) -> None:
    sid = uuid.uuid4()
    db_session.add(SessionToolOverride(session_id=sid, tool_id="mcp.files.read", enabled=True, updated_by="user-1"))
    await db_session.commit()
    dao = GatewayDAO(db_session)
    first = await dao.get_session_tool_overrides(sid)  # held, as a caller may
    assert [r.enabled for r in first] == [True]

    await _changed_elsewhere(db_session, update(SessionToolOverride).where(
        SessionToolOverride.session_id == sid).values(enabled=False))

    assert [r.enabled for r in await dao.get_session_tool_overrides(sid)] == [False]
