"""A failed group lookup is never "in no group" for a rule (ASVS 5.0 V16.5.3).

Usage attribution keeps its old answer, ``None`` (unattributed), so a request never fails over it. A
policy read is told the groups are unknown, and a tool-mode ceiling gets ``groups_unavailable``.
"""

from __future__ import annotations

from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from faden_gateway.db.models.gateway import ProviderType
from faden_gateway.services import extensions
from faden_gateway.services.gateway.tool_classes import (
    CeilingContext,
    Classified,
    Decision,
    ToolClass,
    ToolMode,
    effective,
)
from faden_gateway.services.gateway.tool_classes import decide as tool_decide
from faden_gateway.services.gateway.usage_group import GroupsUnavailableError, UsageGroupResolver
from tests.test_gateway_knowledge_tools import CAN_CALL_TOOLS, WEATHER, _Model, _say
from tests.test_gateway_pipeline_combined import ALIAS, _Observability, _seed
from tests.test_governance import EVENTS, _clean, _faden, _headers  # noqa: F401 - _clean restores the registry
from tests.test_usage_group_resolver import _Clock, _Fetch


@pytest.mark.anyio
async def test_a_failed_lookup_is_unknown_for_policy_and_unattributed_for_usage() -> None:
    fetch = _Fetch({"u1": "g1"}, fail=True)
    clock = _Clock()
    resolver = UsageGroupResolver(fetch, clock=clock, error_ttl_sec=15.0)
    assert await resolver.resolve("u1") is None, "attribution: unattributed, as before"
    with pytest.raises(GroupsUnavailableError):
        await resolver.resolve_for_policy("u1")
    assert fetch.calls == ["u1"], "the failure is remembered as a failure, not queried again at once"

    fetch.fail = False
    clock.now += 16.0
    assert await resolver.resolve_for_policy("u1") == "g1", "read again once the failure's time is up"


@pytest.mark.anyio
async def test_an_empty_answer_stays_an_empty_answer_for_policy() -> None:
    async def none(user_id: str) -> tuple[str, ...]:
        return ()

    resolver: UsageGroupResolver[tuple[str, ...]] = UsageGroupResolver(none, clock=_Clock())
    assert await resolver.resolve_for_policy("u1") == ()


@pytest.mark.anyio
@pytest.mark.parametrize("fails", [True, False], ids=["lookup-fails", "lookup-works"])
async def test_a_ceiling_is_told_when_the_groups_could_not_be_read(
    fails: bool, fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _seed(db_session, provider=ProviderType.VLLM, pii=None, node_metadata=CAN_CALL_TOOLS)
    fastapi_app.state.gateway_observability = _Observability()

    async def memberships(user_id: str) -> tuple[str, ...]:
        if fails:
            raise ConnectionError("backend db down")
        return ("g-eng",)

    fastapi_app.state.group_membership_resolver = UsageGroupResolver(memberships)
    seen: list[CeilingContext] = []

    async def ceiling(ctx: CeilingContext) -> Any:
        seen.append(ctx)

    monkeypatch.setattr(extensions.registry, "tool_mode_ceilings", [ceiling])
    _Model(monkeypatch, _say("Hello."))
    r = await client.post("/v1/chat/completions", headers=_headers(), json={
        "model": ALIAS, "messages": [{"role": "user", "content": "Hi"}],
    })
    assert r.status_code == 200, r.text
    assert seen, "the ceiling was asked"
    if fails:
        assert all(c.groups == () and c.groups_unavailable for c in seen)
    else:
        assert all(c.groups == ("g-eng",) and not c.groups_unavailable for c in seen)


# -- while the groups cannot be read, risky calls ask -----------------------------------------------------


@pytest.mark.anyio
@pytest.mark.parametrize(("chosen", "expected"), [
    (ToolMode.AUTO, ToolMode.ASK),
    (ToolMode.BYPASS, ToolMode.ASK),
    (ToolMode.ASK, ToolMode.ASK),
    (ToolMode.READ_ONLY, ToolMode.READ_ONLY),  # never widened
    (ToolMode.OFF, ToolMode.OFF),
])
async def test_unreadable_groups_cap_the_chat_at_ask(chosen: ToolMode, expected: ToolMode) -> None:
    ctx = CeilingContext(tenant_id="t", user_id="u", groups_unavailable=True)
    got = await effective(chosen, [], ctx, limit=ToolMode.BYPASS, bypass_allowed=True)
    assert (got.mode, got.ceiling) == (expected, ToolMode.ASK), "the cap shows as the chat's ceiling"


@pytest.mark.anyio
async def test_a_narrower_ceiling_still_wins_and_readable_groups_change_nothing() -> None:
    async def read_only(ctx: CeilingContext) -> ToolMode:
        return ToolMode.READ_ONLY

    unknown = CeilingContext(tenant_id="t", user_id="u", groups_unavailable=True)
    assert (await effective(ToolMode.AUTO, [read_only], unknown)).mode is ToolMode.READ_ONLY

    async def broken(ctx: CeilingContext) -> ToolMode:
        raise ConnectionError("backend db down")

    assert (await effective(ToolMode.AUTO, [broken], unknown)).mode is ToolMode.READ_ONLY, (
        "limits that cannot be read either: read-only, as before"
    )
    known = CeilingContext(tenant_id="t", user_id="u", groups=("g-eng",))
    got = await effective(ToolMode.AUTO, [], known)
    assert (got.mode, got.ceiling) == (ToolMode.AUTO, None)


@pytest.mark.parametrize(("tool_class", "open_world", "decision"), [
    (ToolClass.READ, False, Decision.RUN),  # read-only calls continue
    (ToolClass.READ, True, Decision.ASK),  # open-world asks
    (ToolClass.WRITE, False, Decision.ASK),
    (ToolClass.DESTRUCTIVE, False, Decision.ASK),
    (ToolClass.UNKNOWN, False, Decision.ASK),
])
def test_under_the_cap_only_read_only_calls_run_unasked(
    tool_class: ToolClass, open_world: bool, decision: Decision,
) -> None:
    assert tool_decide(ToolMode.ASK, Classified(name="t", tool_class=tool_class, source="rule", open_world=open_world)) is decision


@pytest.mark.anyio
async def test_a_chat_set_to_auto_runs_at_ask_while_the_groups_cannot_be_read(
    fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _seed(db_session, provider=ProviderType.VLLM, pii=None, node_metadata=CAN_CALL_TOOLS)
    fastapi_app.state.gateway_observability = _Observability()

    async def memberships(user_id: str) -> tuple[str, ...]:
        raise ConnectionError("backend db down")

    async def no_limit(ctx: CeilingContext) -> None:
        return None

    fastapi_app.state.group_membership_resolver = UsageGroupResolver(memberships)
    monkeypatch.setattr(extensions.registry, "tool_mode_ceilings", [no_limit])
    _Model(monkeypatch, _say("Hello."))
    r = await client.post("/v1/chat/completions", headers=_headers(**EVENTS, **{"X-Faden-Tool-Mode": "auto"}), json={
        "model": ALIAS, "stream": True, "tools": [WEATHER], "messages": [{"role": "user", "content": "Hi"}],
    })
    assert r.status_code == 200, r.text
    [mode] = [e["value"] for e in _faden(r.text) if e.get("name") == "faden.tool_mode"]
    assert (mode["tool_mode"], mode["effective_tool_mode"], mode["tool_mode_ceiling"]) == ("auto", "ask", "ask")
