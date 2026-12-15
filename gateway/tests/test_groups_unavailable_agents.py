"""Groups that cannot be read on the agent routes and in the console view (0.15c, ASVS 5.0 V16.5.3).

A failed read is not "in no group": a rule kept for a group must not be skipped because the read failed.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from faden_gateway.db.models.gateway import ApprovalGrant
from faden_gateway.services import extensions
from faden_gateway.services.gateway import grants
from faden_gateway.services.gateway.tool_classes import CeilingContext, CeilingUnavailableError, ToolMode
from faden_gateway.services.gateway.usage_group import UsageGroupResolver, policy_groups
from faden_gateway.web.api.v1.agents import grant_limits, tool_mode_ceiling
from faden_gateway.web.api.v1.views import _effective_tool_mode
from tests.test_agent_routes import _Backend, _profile, backend  # noqa: F401 - backend: the fixture
from tests.test_bypass import SUPPORTS, _bypass
from tests.test_bypass_step_up import _paused_bypass, _settings  # noqa: F401 - _settings: Bypass allowed
from tests.test_gateway_knowledge_tools import _call, _Model
from tests.test_grants import (  # noqa: F401 - db_session, engine: the fixtures
    GRANTS,
    _auth,
    _calls_used,
    _chat,
    _seed,
    _told,
    db_session,
    engine,
    needs_postgres,
)


def _request(*, fails: bool) -> Any:
    async def memberships(user_id: str) -> tuple[str, ...]:
        if fails:
            raise ConnectionError("backend db down")
        return ("g-eng",)

    state = SimpleNamespace(group_membership_resolver=UsageGroupResolver(memberships))
    return SimpleNamespace(app=SimpleNamespace(state=state))


AUTH = SimpleNamespace(tenant_id="t", user_id="u")
PROFILE = SimpleNamespace(id="a")


@pytest.mark.anyio
async def test_policy_groups_tells_a_failure_from_no_group() -> None:
    assert await policy_groups(None, "u") == ((), False), "no resolver: as before"
    assert await policy_groups(_request(fails=False).app.state.group_membership_resolver, "u") == (("g-eng",), False)
    assert await policy_groups(_request(fails=True).app.state.group_membership_resolver, "u") == ((), True)


@pytest.mark.anyio
@pytest.mark.parametrize("fails", [True, False], ids=["lookup-fails", "lookup-works"])
async def test_the_agent_ceiling_is_ask_at_most_while_the_groups_cannot_be_read(
    fails: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[CeilingContext] = []

    async def no_limit(ctx: CeilingContext) -> None:
        seen.append(ctx)

    monkeypatch.setattr(extensions.registry, "tool_mode_ceilings", [no_limit])
    got = await tool_mode_ceiling(_request(fails=fails), AUTH, PROFILE)
    if fails:
        assert got is ToolMode.ASK, "so Bypass is not offered"
        assert seen[0].groups == () and seen[0].groups_unavailable
    else:
        assert got is None, "nothing changes while the groups can be read"
        assert seen[0].groups == ("g-eng",) and not seen[0].groups_unavailable


@pytest.mark.anyio
async def test_a_narrower_agent_ceiling_still_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    async def read_only(ctx: CeilingContext) -> ToolMode:
        return ToolMode.READ_ONLY

    monkeypatch.setattr(extensions.registry, "tool_mode_ceilings", [read_only])
    assert await tool_mode_ceiling(_request(fails=True), AUTH, PROFILE) is ToolMode.READ_ONLY


@pytest.mark.anyio
async def test_a_bypass_does_not_resume_while_the_groups_cannot_be_read(monkeypatch: pytest.MonkeyPatch) -> None:
    async def bypass(ctx: CeilingContext) -> ToolMode:
        return ToolMode.BYPASS

    monkeypatch.setattr(extensions.registry, "tool_mode_ceilings", [bypass])
    with pytest.raises(CeilingUnavailableError):
        await tool_mode_ceiling(_request(fails=True), AUTH, PROFILE, strict=True)
    assert await tool_mode_ceiling(_request(fails=False), AUTH, PROFILE, strict=True) is ToolMode.BYPASS


@pytest.mark.anyio
async def test_no_grant_is_made_while_the_groups_cannot_be_read(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[Any] = []

    async def limit(ctx: Any) -> None:
        asked.append(ctx)

    monkeypatch.setattr(extensions.registry, "grant_limits", [limit])
    with pytest.raises(grants.LimitsUnavailableError):
        await grant_limits(_request(fails=True), AUTH, PROFILE, "bypass")
    assert asked == [], "a limit is not asked about a person whose groups are unknown"
    assert await grant_limits(_request(fails=False), AUTH, PROFILE, "bypass") == grants.Limits()
    assert asked[0].groups == ("g-eng",)


@pytest.mark.anyio
async def test_without_grant_limits_the_groups_are_not_read(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(extensions.registry, "grant_limits", [])
    assert await grant_limits(_request(fails=True), AUTH, PROFILE) == grants.Limits()


@pytest.mark.anyio
@pytest.mark.parametrize(("fails", "expected"), [(True, ToolMode.ASK), (False, ToolMode.AUTO)])
async def test_the_console_shows_the_capped_mode(
    fails: bool, expected: ToolMode, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def no_limit(ctx: CeilingContext) -> None:
        return None

    monkeypatch.setattr(extensions.registry, "tool_mode_ceilings", [no_limit])
    got = await _effective_tool_mode(_request(fails=fails), AUTH, "s", "auto")
    assert got.mode is expected, "the console shows what the gateway applies to the chat"


# -- the grant routes, on Postgres ------------------------------------------------------------------------


def _groups_cannot_be_read(app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    """From now on the read of anyone's groups fails, while rules that would let everything pass are registered."""
    async def memberships(user_id: str) -> tuple[str, ...]:
        raise ConnectionError("backend db down")

    async def no_limit(ctx: Any) -> None:
        return None

    monkeypatch.setattr(app.state, "group_membership_resolver", UsageGroupResolver(memberships), raising=False)
    monkeypatch.setattr(extensions.registry, "tool_mode_ceilings", [no_limit])
    monkeypatch.setattr(extensions.registry, "grant_limits", [no_limit])


@pytest.mark.anyio
@needs_postgres
async def test_the_routes_make_and_extend_no_grant_while_the_groups_cannot_be_read(
    monkeypatch: pytest.MonkeyPatch,
    fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession,  # noqa: F811 - the fixture
    backend: _Backend,  # noqa: F811 - the fixture
) -> None:
    backend.put(_profile(max_level="bypass"))
    fastapi_app.state.agent_directory.invalidate()
    time_grant = {"kind": "time", "tools": ["update_page"], "minutes": 30}
    made = await client.post(GRANTS, headers=_auth(), json=time_grant)
    assert made.status_code == 201, made.text

    _groups_cannot_be_read(fastapi_app, monkeypatch)
    for body in (time_grant, {"kind": "bypass", "minutes": 30}):
        r = await client.post(GRANTS, headers={**_auth(), **SUPPORTS}, json=body)
        assert (r.status_code, r.json()["error"]["code"]) == (503, "grant_limits_unavailable"), r.text
    extended = await client.post(f"{GRANTS}/{made.json()['id']}/extend", headers=_auth(), json={"minutes": 5})
    assert (extended.status_code, extended.json()["error"]["code"]) == (503, "grant_limits_unavailable")
    count = (await db_session.execute(text("SELECT count(*) FROM approval_grant"))).scalar_one()
    assert count == 1, "only the grant made before"


@pytest.mark.anyio
@needs_postgres
@pytest.mark.parametrize("rule", ["grant_limits", "tool_mode_ceilings"])
async def test_a_paused_bypass_stays_paused_while_the_groups_cannot_be_read(
    *, rule: str, monkeypatch: pytest.MonkeyPatch,
    fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession,  # noqa: F811 - the fixture
    backend: _Backend,  # noqa: F811 - the fixture
) -> None:
    """With only one kind of rule registered, so each of the route's two checks refuses on its own."""
    backend.put(_profile(max_level="bypass"))
    fastapi_app.state.agent_directory.invalidate()
    grant_id = await _paused_bypass(client)

    _groups_cannot_be_read(fastapi_app, monkeypatch)
    other = "tool_mode_ceilings" if rule == "grant_limits" else "grant_limits"
    monkeypatch.setattr(extensions.registry, other, [])
    refused = await client.post(f"{GRANTS}/{grant_id}/resume", headers=_auth())
    assert (refused.status_code, refused.json()["error"]["code"]) == (503, "grant_limits_unavailable"), refused.text
    status = (await db_session.execute(
        select(ApprovalGrant.status).where(ApprovalGrant.id == uuid.UUID(grant_id)),
    )).scalar_one()
    assert status == "paused", "not resumed, and not ended for an outage"


@pytest.mark.anyio
@needs_postgres
@pytest.mark.parametrize(("fails", "told", "used"), [(False, [("used", None)], 1), (True, [("ask", False)], 0)],
                         ids=["groups-read", "groups-unreadable"])
async def test_a_running_bypass_covers_no_call_while_the_groups_cannot_be_read(  # noqa: PLR0913
    *, fails: bool, told: list[tuple[str, Any]], used: int, monkeypatch: pytest.MonkeyPatch,
    fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession,  # noqa: F811 - the fixture
    backend: _Backend,  # noqa: F811 - the fixture
) -> None:
    await _seed(db_session)
    backend.put(_profile(max_level="bypass", host_tool_contract=({"name": "update_page", "risk": "destructive"},)))
    fastapi_app.state.agent_directory.invalidate()
    grant = (await _bypass(client)).json()
    if fails:
        _groups_cannot_be_read(fastapi_app, monkeypatch)
    _Model(monkeypatch, _call("update_page", {"page": 3}))
    assert _told(await _chat(client, "bypass")) == told
    assert await _calls_used(db_session, grant["id"]) == used
