"""Tool rules on top of the tool classes: allow, ask first and deny; the admin's and the person's own.

The order (``tool_classes.permit``, ``governance.ToolRuleCheck``): a tool the mode hides stays hidden; a deny at
any level refuses, also under a Bypass grant; the mode and the author's ``approval`` decide (``decide``,
unchanged); an "ask first" rule asks; an admin's ``allow`` lifts the mode's question for read and write tools
only, the open-world question below Auto included (owner decision, 27 Dec 2026), never the author's. Rules
that cannot be read make every call that would run ask. ASVS 5.0 V8.3.1: the gateway decides.
"""

from __future__ import annotations

import asyncio
import importlib.util
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from faden_gateway.db.models.gateway import ProviderType, ToolClassification, ToolRule
from faden_gateway.services.gateway import governance as gov
from faden_gateway.services.gateway import tool_classes as tc
from faden_gateway.services.gateway.service import GatewayService, ToolModeCheck
from tests.test_gateway_knowledge_tools import _call, _Knowledge, _Model, _say
from tests.test_gateway_pipeline_combined import ALIAS, _Observability, _seed, _token
from tests.test_governance import EVENTS, _decisions, _faden, _headers, _rule
from tests.test_session_tool_switches import _MCP, SEARCH, _ready

M, C, D = tc.ToolMode, tc.ToolClass, tc.Decision

_MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "faden_gateway/db/migrations/versions/2026-12-28-13-00_t00lru1e5.py"
)


@pytest.fixture(autouse=True)
def _fresh_rules() -> Iterator[None]:
    gov.tool_rules.invalidate()
    tc.class_rules.invalidate()
    yield
    gov.tool_rules.invalidate()
    tc.class_rules.invalidate()


# -- the order, without a database --------------------------------------------------------------------------

TOOL = "the_tool"


def _rule_of(action: str, *, level: str = "admin", rule_id: str = "", agent_id: str | None = None) -> gov.Rule:
    return gov.Rule(
        id=rule_id or f"{level}-{action}", name=f"{level} {action}", pattern="the_*", action=action,
        message=f"The admin says {action}.", category="tool_rule",
        scope="user" if level == "user" else "tenant", agent_id=agent_id,
    )


async def _ends(  # noqa: PLR0913, PLR0917 - one truth-table row
    mode: M, tool_class: C, approval: str | None, open_world: bool, rules: tuple[gov.Rule, ...], grant: bool,
) -> tuple[str, str]:
    """How a call ends, and what decided, as the gateway's checks and a live Bypass grant settle it.

    The grant covers a call only when the mode alone asks (``service._covered``): never a refusal, a rule's
    question, or the author's ``always`` (a floor item).
    """
    check = gov.ToolRuleCheck(rules)
    classifier = tc.Classifier(
        contract={TOOL: tool_class.value}, approvals={TOOL: approval} if approval else None,
        rules=(tc.ClassRule(TOOL, tool_class.value, open_world=open_world),) if tool_class is not C.UNKNOWN else (),
        allows=check.allows(),
    )
    ctx = gov.GovernanceContext(stage=gov.GovernanceStage.TOOL, tenant_id="t", user_id="u", agent_id=None,
                                session_id=None, request_id="r", tool_id=TOOL)
    verdict = await gov.decide([check, ToolModeCheck(classifier, mode)], ctx)
    if verdict is None:
        lifted = tc.permit(mode, classifier, TOOL).lifted_by
        return "RUN", "admin allow" if lifted else "mode"
    by = verdict.decision.decided_by or {}
    if verdict.blocked:
        return ("HIDDEN", "mode") if verdict.check == ToolModeCheck.name else ("BLOCK", f"{by['level']} rule")
    mode_only = all(r["check"] == ToolModeCheck.name for r in verdict.reasons) and approval != "always"
    if grant and mode_only:
        return "RUN", "grant"
    return "ASK", f"{by['level']} rule" if by.get("kind") == "rule" else by.get("kind", "?")


A_ALLOW, A_ASK, A_DENY = _rule_of("allow"), _rule_of("approval_required"), _rule_of("deny")
U_ASK, U_DENY = _rule_of("approval_required", level="user"), _rule_of("deny", level="user")

#: DESIGN.md 5.3, rows 1-26: mode, class, author, open-world, rules, grant -> result, decided by.
_ROWS = [
    (M.OFF, C.READ, None, False, (A_ALLOW,), False, ("HIDDEN", "mode")),  # 1 F4
    (M.READ_ONLY, C.WRITE, None, False, (A_ALLOW,), False, ("HIDDEN", "mode")),  # 2 F4
    (M.READ_ONLY, C.READ, None, False, (), False, ("RUN", "mode")),  # 3
    (M.READ_ONLY, C.READ, None, True, (), False, ("ASK", "mode")),  # 4 open-world
    (M.READ_ONLY, C.READ, None, True, (A_ALLOW,), False, ("RUN", "admin allow")),  # 5 D1
    (M.ASK, C.READ, None, False, (), False, ("RUN", "mode")),  # 6
    (M.ASK, C.READ, None, False, (U_ASK,), False, ("ASK", "user rule")),  # 7
    (M.ASK, C.READ, None, False, (U_DENY,), False, ("BLOCK", "user rule")),  # 8
    (M.ASK, C.WRITE, None, False, (), False, ("ASK", "mode")),  # 9
    (M.ASK, C.WRITE, None, False, (A_ALLOW,), False, ("RUN", "admin allow")),  # 10 (O14)
    (M.ASK, C.WRITE, None, False, (A_ALLOW, U_ASK), False, ("ASK", "user rule")),  # 11 F6
    (M.ASK, C.WRITE, None, False, (A_ALLOW, A_DENY), False, ("BLOCK", "admin rule")),  # 12 F3
    (M.ASK, C.WRITE, "always", False, (A_ALLOW,), False, ("ASK", "author")),  # 13
    (M.ASK, C.WRITE, "ask", False, (A_ALLOW,), False, ("ASK", "author")),  # 14 (O2)
    (M.ASK, C.WRITE, "never", False, (), False, ("RUN", "mode")),  # 15
    (M.ASK, C.READ, None, True, (), False, ("ASK", "mode")),  # 16 open-world
    (M.ASK, C.READ, None, True, (A_ALLOW,), False, ("RUN", "admin allow")),  # 17 D1
    (M.ASK, C.DESTRUCTIVE, None, False, (A_ALLOW,), False, ("ASK", "mode")),  # 18 F5
    (M.ASK, C.UNKNOWN, None, False, (A_ALLOW,), False, ("ASK", "mode")),  # 19 F5
    (M.AUTO, C.WRITE, None, True, (), False, ("RUN", "mode")),  # 20
    (M.AUTO, C.DESTRUCTIVE, None, False, (A_ALLOW,), False, ("ASK", "mode")),  # 21 F5
    (M.BYPASS, C.DESTRUCTIVE, None, False, (), True, ("RUN", "grant")),  # 22
    (M.BYPASS, C.DESTRUCTIVE, None, False, (A_DENY,), True, ("BLOCK", "admin rule")),  # 23 F3
    (M.BYPASS, C.UNKNOWN, None, False, (U_DENY,), True, ("BLOCK", "user rule")),  # 24 F3
    (M.BYPASS, C.WRITE, None, False, (A_ASK,), True, ("ASK", "admin rule")),  # 25
    (M.BYPASS, C.DESTRUCTIVE, None, False, (), False, ("ASK", "mode")),  # 26
]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("mode", "tool_class", "approval", "open_world", "rules", "grant", "expected"),
    _ROWS, ids=[f"row-{n}" for n in range(1, len(_ROWS) + 1)],
)
async def test_the_order_of_modes_and_rules(  # noqa: PLR0913, PLR0917 - one truth-table row
    mode: M, tool_class: C, approval: str | None, open_world: bool, rules: tuple[gov.Rule, ...], grant: bool,
    expected: tuple[str, str],
) -> None:
    assert await _ends(mode, tool_class, approval, open_world, rules, grant) == expected


@pytest.mark.parametrize("tool_class", list(C))
@pytest.mark.parametrize("mode", list(M))
def test_an_allow_never_shows_a_hidden_tool_nor_lifts_a_destructive_or_unknown_one(mode: M, tool_class: C) -> None:
    """F4, F5 over every mode and class: an allow changes ``decide`` only by lifting a read or write tool's ask."""
    rules = (tc.ClassRule(TOOL, tool_class.value),) if tool_class is not C.UNKNOWN else ()
    plain = tc.Classifier(rules=rules)
    allowed = tc.Classifier(rules=rules, allows=(tc.AllowRule("a1", "*"),))
    before, after = tc.decide(mode, plain.classify(TOOL)), tc.permit(mode, allowed, TOOL).decision
    if before is D.ASK and tool_class in (C.READ, C.WRITE):
        assert after is D.RUN
    else:
        assert after is before


def test_a_persons_allow_never_lifts_anything() -> None:
    """F6: only an admin's ``allow`` reaches ``permit``; a person's own, were one read, is left out.

    The API and the database refuse one in the first place.
    """
    forged = gov.Rule(id="u1", name="mine", pattern="*", action="allow", message="", category="tool_rule", scope="user")
    assert gov.ToolRuleCheck((forged,)).allows() == ()


@pytest.mark.parametrize(("pattern", "lifts"), [
    ("web_search", True), ("the_*", True), ("mcp.github.*", True), ("mcp.github.delete_*", True),
    ("mcp.github.list", True), ("mcpx_*", True),
    ("*", False), ("we*", False), ("mcp*", False), ("mcp.*", False), ("mcp.git*", False), ("mcp..*", False),
    ("mcp?*", False), ("[a-z]*", False), ("??????*", False), ("web_searc?", False), ("mcp.github.[a-z]*", False),
])
def test_an_allow_that_spans_many_tools_lifts_nothing(pattern: str, lifts: bool) -> None:
    """F10: a row the backend would refuse (typed by hand, say) lifts nothing; one MCP server's tools do.

    ``mcp.*`` and ``mcp*`` span every MCP server's tools; ``mcp.github.*`` names one server's. ``?`` and ``[``
    are wildcards too: ``mcp?*`` and ``[a-z]*`` would span nearly every tool.
    """
    assert tc.names_its_tools(pattern) is lifts
    rule = gov.Rule(id="a1", name="wide", pattern=pattern, action="allow", message="", category="tool_rule")
    assert [a.pattern for a in gov.ToolRuleCheck((rule,)).allows()] == ([pattern] if lifts else [])


def test_a_rule_for_one_agent_holds_in_that_agents_requests_only() -> None:
    check = gov.ToolRuleCheck((_rule_of("deny", agent_id="office"),))
    assert check.match(TOOL, "office") is not None
    assert check.match(TOOL, "desktop") is None
    assert check.match(TOOL, None) is None, "a plain chat is no agent's"
    allow = tc.AllowRule("a1", "the_*", agent_id="office")
    write = (tc.ClassRule(TOOL, "write"),)
    assert tc.permit(M.ASK, tc.Classifier(rules=write, allows=(allow,), agent_id="office"), TOOL).decision is D.RUN
    assert tc.permit(M.ASK, tc.Classifier(rules=write, allows=(allow,), agent_id="desktop"), TOOL).decision is D.ASK


def test_an_allow_never_lifts_a_class_the_mcp_server_claims() -> None:
    """F1, F5: with an ``annotations`` rule the class is the MCP server's word; an allow does not trust it.

    The same tool classified ``write`` by the admin is lifted; one whose server says "not destructive", or "read
    only" for an open-world tool, keeps the question the mode asks.
    """
    allow = (tc.AllowRule("a1", "mcp_x__*"),)
    said = {
        "mcp_x__wipe": {"destructiveHint": False},
        "mcp_x__fetch": {"readOnlyHint": True, "openWorldHint": True},
    }
    trusted = tc.Classifier(rules=(tc.ClassRule("mcp_x__*", "annotations"),), annotations=said, allows=allow)
    wipe = tc.permit(M.ASK, trusted, "mcp_x__wipe")
    assert (wipe.tool.tool_class, wipe.tool.source, wipe.decision, wipe.lifted_by) == (
        C.WRITE, "annotations", D.ASK, None,
    )
    fetch = tc.permit(M.ASK, trusted, "mcp_x__fetch")
    assert (fetch.tool.tool_class, fetch.decision, fetch.lifted_by) == (C.READ, D.ASK, None)
    admin = tc.Classifier(rules=(tc.ClassRule("mcp_x__*", "write"),), annotations=said, allows=allow)
    assert tc.permit(M.ASK, admin, "mcp_x__wipe").decision is D.RUN


@pytest.mark.anyio
async def test_rules_read_on_every_call_are_not_kept(db_session: AsyncSession) -> None:
    """No cache entry per person that is never read again (TTL 0)."""
    rules = gov.ToolRules()
    await rules.for_tenant(db_session, "tenant-a", "user-1")
    await rules.for_tenant(db_session, "tenant-a", "user-2")
    assert rules._cache == {}  # noqa: SLF001


@pytest.mark.parametrize(("pattern", "tool", "matches"), [
    ("own-planner__add_task", "own-planner__add_task", True),
    ("own-planner__*", "own-planner__add_task", True),
    ("own-planner__*", "notebook__create_note", False),
    ("notebook__create_note", "notebook__create_note", True),
])
def test_plugin_tool_names_match_as_the_admin_wrote_them(pattern: str, tool: str, matches: bool) -> None:
    """Plugin tools are named ``<plugin>__<tool>``, with hyphens: an exact name and a glob over a plugin."""
    rule = gov.Rule(id="r1", name="n", pattern=pattern, action="deny", message="No.", category="tool_rule")
    assert rule.applies(tool, None) is matches


@pytest.mark.anyio
async def test_the_reason_names_the_rule_and_its_level() -> None:
    """F12: the pattern and the level, in the text and as ``decidedBy``."""
    ctx = gov.GovernanceContext(stage=gov.GovernanceStage.TOOL, tenant_id="t", user_id="u", agent_id=None,
                                session_id=None, request_id="r", tool_id=TOOL)
    admin = await gov.ToolRuleCheck((A_ASK,)).check(ctx)
    assert admin is not None and admin.message == 'The admin says approval_required. (rule "the_*", set by your administrator)'
    assert admin.decided_by == {
        "kind": "rule", "level": "admin", "action": "approval_required", "pattern": "the_*", "ruleId": A_ASK.id,
    }
    mine = await gov.ToolRuleCheck((U_DENY,)).check(ctx)
    assert mine is not None and mine.message == 'You switched this tool off (your rule "the_*").'
    assert mine.decided_by is not None and mine.decided_by["level"] == "user"


# -- through the gateway ------------------------------------------------------------------------------------

WEB_SEARCH = {"type": "function", "function": {"name": "web_search", "parameters": {"type": "object", "properties": {}}}}
READ_RESULT = {"type": "function", "function": {"name": "read_result", "parameters": {"type": "object", "properties": {}}}}


async def _setup(fastapi_app: FastAPI, db: AsyncSession) -> None:
    await _seed(db, provider=ProviderType.VLLM, pii=None)
    fastapi_app.state.gateway_observability = _Observability()


def _marks(raw: str) -> list[dict[str, Any]]:
    return [e["value"] for e in _faden(raw) if e.get("name") == "faden.approval_required"]


async def _ask_once(client: AsyncClient, tool: dict[str, Any], mode: str = "ask") -> str:
    r = await client.post("/v1/chat/completions", headers=_headers(**EVENTS, **{"X-Faden-Tool-Mode": mode}), json={
        "model": ALIAS, "stream": True, "tools": [tool], "messages": [{"role": "user", "content": "Go."}],
    })
    assert r.status_code == 200, r.text
    return r.text


@pytest.mark.anyio
async def test_web_search_asks_in_ask_mode_until_an_admin_allows_it(
    fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The owner's test for D1: web_search is open-world whatever its class; an admin allow runs it unasked.

    Without the rule the client is told to ask (no allow is seeded: C2). With it, no question, and a decision
    record names the rule that let the call run (C3).
    """
    await _setup(fastapi_app, db_session)
    _Model(monkeypatch, _call("web_search", {"query": "launch date"}))
    [mark] = _marks(await _ask_once(client, WEB_SEARCH))
    assert (mark["toolClass"], mark["rule"], mark.get("openWorld")) == ("read", False, True)
    assert mark["decidedBy"]["kind"] == "mode"
    assert await _decisions(db_session) == []

    await _rule(db_session, "web_search", "allow", "Web search may run.")
    _Model(monkeypatch, _call("web_search", {"query": "launch date"}))
    assert _marks(await _ask_once(client, WEB_SEARCH)) == [], "lifted by the admin's allow"
    [record] = await _decisions(db_session)
    rule_id = (await db_session.execute(select(ToolRule.id))).scalar_one()
    assert (record.outcome, record.tool_id, record.policy_id) == ("allowed", "web_search", str(rule_id))
    assert record.message == 'Ran without asking: administrator rule "web_search" (allow).'


@pytest.mark.anyio
async def test_an_allow_does_not_lift_web_search_in_ask_mode_for_a_deny_of_the_person(
    fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The person's own deny wins over the admin's allow (F3, F6); another person's rule changes nothing."""
    await _setup(fastapi_app, db_session)
    await _rule(db_session, "web_search", "allow", "Web search may run.")
    db_session.add(ToolRule(tenant_id="user:user-2", name="not mine", tool_pattern="web_*", action="deny", message="",
                            scope="user", user_id="user-2"))
    await db_session.flush()
    _Model(monkeypatch, _call("web_search", {"query": "x"}))
    assert _marks(await _ask_once(client, WEB_SEARCH)) == [], "another person's rule"

    db_session.add(ToolRule(tenant_id="user:user-1", name="mine", tool_pattern="web_*", action="deny", message="",
                            scope="user", user_id="user-1"))
    await db_session.flush()
    _Model(monkeypatch, _call("web_search", {"query": "x"}))
    raw = await _ask_once(client, WEB_SEARCH)
    # Refused before the model sees it: the tool is not offered (``_screen_client_tools``).
    denied = next(e["value"] for e in _faden(raw) if e.get("name") == "faden.tool_denied")
    assert denied["message"] == 'You switched this tool off (your rule "web_*").'
    assert (denied["decidedBy"]["level"], denied["decidedBy"]["action"]) == ("user", "deny")


UNWRITTEN = 'This tool asks first: the record of administrator rule "{}" (allow) could not be written.'


@pytest.fixture
def records_fail(monkeypatch: pytest.MonkeyPatch) -> None:
    """No decision record can be written during the stream (``record_on_own_session`` says so with ``None``)."""

    async def unwritten(*_args: object, **_kwargs: object) -> tuple[None, None]:
        return None, None

    monkeypatch.setattr(gov, "record_on_own_session", unwritten)


@pytest.mark.anyio
async def test_a_call_an_allow_lets_run_asks_when_its_record_cannot_be_written(
    fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
    records_fail: None,
) -> None:
    """F12, failing closed: no call runs unasked by an allow that no record names; it asks, and says why.

    The client's tool: the client is told to ask (the mode's question, so a grant or an approval for the chat
    answers it, as without the rule). An agent's client that cannot be asked does not get the call
    (``test_client_tools_without_events.py``).
    """
    await _setup(fastapi_app, db_session)
    await _rule(db_session, "web_search", "allow", "Web search may run.")
    _Model(monkeypatch, _call("web_search", {"query": "launch date"}))
    [mark] = _marks(await _ask_once(client, WEB_SEARCH))
    assert mark["message"] == UNWRITTEN.format("web_search")
    assert (mark["rule"], mark["decidedBy"]["kind"]) == (False, "mode")


@pytest.mark.anyio
async def test_a_gateway_tool_an_allow_lets_run_asks_when_its_record_cannot_be_written(
    fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
    records_fail: None,
) -> None:
    """The same for a tool the gateway runs: ``knowledge_search``, a writing tool here, asks in Ask."""
    await _ready(fastapi_app, db_session)
    db_session.add(ToolClassification(tenant_id="tenant-a", tool_pattern="knowledge_search", tool_class="write",
                                      priority=10, origin="admin"))
    await _rule(db_session, "knowledge_*", "allow", "The knowledge base may be searched.")
    knowledge = _Knowledge(monkeypatch)
    _Model(monkeypatch, _call("knowledge_search", {"query": "launch"}), _say("Done."))

    async def decline() -> int:
        for _ in range(300):
            if gov.approvals.waiting():
                approval = gov.approvals.waiting()[0]
                return (await client.post(f"/v1/approvals/{approval}", headers=_headers(),
                                          json={"approved": False})).status_code
            await asyncio.sleep(0.01)
        return 0

    ask = client.post("/v1/chat/completions", headers=_headers(**EVENTS, **{"X-Faden-Tool-Mode": "ask"}), json={
        "model": ALIAS, "stream": True, "messages": [{"role": "user", "content": "When?"}],
    })
    r, answered = await asyncio.gather(ask, decline())
    assert answered == 200, "the person was asked"
    [mark] = _marks(r.text)
    assert mark["message"] == UNWRITTEN.format("knowledge_*")
    assert knowledge.searches == [], "declined, it did not run"


@pytest.mark.anyio
async def test_the_tool_list_shows_what_an_allow_lets_run(
    fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The chat's tool list says what a call would meet: an allow shows as running, its rule named.

    A person's own "Ask first" that also matches still asks, as in the chat (F3, F6).
    """
    await _ready(fastapi_app, db_session)
    _MCP(monkeypatch, SEARCH)
    db_session.add(ToolClassification(tenant_id="tenant-a", tool_pattern=SEARCH, tool_class="write", priority=10,
                                      origin="admin"))
    await db_session.flush()
    headers = {"Authorization": f"Bearer {_token()}"}

    async def listed() -> tuple[str, str | None]:
        [entry] = (await client.get("/v1/tools/catalog", headers=headers)).json()["tools"]
        return entry["mode_decision"], entry["mode_reason"]

    assert (await listed())[0] == "ask"
    await _rule(db_session, "mcp.github.*", "allow", "GitHub may run.")
    assert await listed() == ("run", 'Runs without asking: administrator rule "mcp.github.*" (allow).')
    db_session.add(ToolRule(tenant_id="user:user-1", name="mine", tool_pattern=SEARCH, action="approval_required",
                            message="", scope="user", user_id="user-1"))
    await db_session.flush()
    assert (await listed())[0] == "ask"


@pytest.mark.anyio
async def test_unreadable_rules_make_a_call_that_would_run_ask(
    fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """F7: read_result runs unasked in Ask; with the rules unreadable it asks, for this call alone."""
    await _setup(fastapi_app, db_session)
    _Model(monkeypatch, _call("read_result", {"id": "r1"}))
    assert _marks(await _ask_once(client, READ_RESULT)) == []

    async def broken(*_args: object, **_kwargs: object) -> tuple[gov.Rule, ...]:
        raise OperationalError("SELECT", {}, ConnectionError("database gone"))

    monkeypatch.setattr(gov.tool_rules, "for_tenant", broken)
    _Model(monkeypatch, _call("read_result", {"id": "r1"}))
    [mark] = _marks(await _ask_once(client, READ_RESULT))
    assert mark["rule"] is True, "a floor item: no approval for the chat or grant answers it"
    assert "could not be read" in mark["message"] and mark["decidedBy"] == {"kind": "unavailable"}


@pytest.mark.anyio
async def test_unreadable_rules_ask_and_say_so_in_reason_and_record() -> None:
    """Owner decision, 28 Dec 2026: while the rules cannot be read, a call asks, and what decided says why."""
    ctx = gov.GovernanceContext(stage=gov.GovernanceStage.TOOL, tenant_id="t", user_id="u", agent_id=None,
                                session_id=None, request_id="r", tool_id=TOOL)
    verdict = await gov.decide([gov.UnreadableRulesCheck()], ctx)
    assert verdict is not None and verdict.decision.outcome == "approval_required"
    assert verdict.decision.message == (
        "Your administrator's tool rules could not be read right now, so this tool asks first."
    )
    assert (verdict.decision.category, verdict.decision.policy_id) == ("unavailable", "tool_rules:unavailable")
    assert verdict.decision.policy_name == "Tool rules unreadable"
    assert verdict.decision.decided_by == {"kind": "unavailable"}


@pytest.mark.anyio
async def test_only_a_database_or_network_error_counts_as_unreadable(db_session: AsyncSession) -> None:
    """A fault in the code is not taken for unreadable rules: it ends the request refused, not asking.

    On Postgres each read runs in a savepoint of the request's session: ``test_unreadable_rules_postgres.py``.
    """

    async def database() -> None:
        raise OperationalError("SELECT", {}, ConnectionError("database gone"))

    async def network() -> None:
        raise ConnectionRefusedError

    async def fault() -> None:
        raise RuntimeError("a bug")

    service = cast("GatewayService", SimpleNamespace(dao=SimpleNamespace(session=db_session)))
    assert await GatewayService._read_rules(service, database) is None  # noqa: SLF001
    assert await GatewayService._read_rules(service, network) is None  # noqa: SLF001
    with pytest.raises(RuntimeError):
        await GatewayService._read_rules(service, fault)  # noqa: SLF001


@pytest.mark.anyio
async def test_the_database_refuses_a_persons_allow(db_session: AsyncSession) -> None:
    """F6 in the database too (``ck_tool_rule_user``)."""
    with pytest.raises(IntegrityError):
        async with db_session.begin_nested():
            db_session.add(ToolRule(tenant_id="user:user-1", name="mine", tool_pattern="*", action="allow", message="",
                                    scope="user", user_id="user-1"))


@pytest.mark.anyio
async def test_a_persons_rule_never_carries_a_tenant(db_session: AsyncSession) -> None:
    """F2 on going back: 0.7.4.1 reads rules by tenant alone, so a person's rule keeps ``user:<id>`` instead."""
    with pytest.raises(IntegrityError):
        async with db_session.begin_nested():
            db_session.add(ToolRule(tenant_id="tenant-a", name="mine", tool_pattern="*", action="deny", message="",
                                    scope="user", user_id="user-1"))
    db_session.add(ToolRule(tenant_id="user:user-1", name="mine", tool_pattern="*", action="deny", message="",
                            scope="user", user_id="user-1"))
    await db_session.flush()
    as_0741_reads = (await db_session.execute(
        select(ToolRule).where(ToolRule.tenant_id == "tenant-a", ToolRule.enabled.is_(True)),
    )).scalars().all()
    assert as_0741_reads == []
    assert [r.scope for r in await gov.tool_rules.for_tenant(db_session, "tenant-a", "user-1")] == ["user"]


@pytest.mark.anyio
async def test_the_upgrade_switches_off_every_old_allow(db_session: AsyncSession) -> None:
    """F8: an ``allow`` changed nothing before 0.7.5; left on, it would lift questions after the upgrade."""
    spec = importlib.util.spec_from_file_location("t00lru1e5", _MIGRATION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    await _rule(db_session, "mcp.github.*", "allow", "GitHub is fine.")
    await _rule(db_session, "mcp.github.delete_*", "deny", "Never.")
    await db_session.execute(text(vars(module)["SWITCH_OFF_LEGACY_ALLOW"]))
    rows = (await db_session.execute(select(ToolRule.action, ToolRule.enabled, ToolRule.disabled_reason))).all()
    assert sorted(rows) == [("allow", False, "legacy_allow"), ("deny", True, None)]
    assert [r.action for r in await gov.tool_rules.for_tenant(db_session, "tenant-a")] == ["deny"]


@pytest.mark.anyio
async def test_one_tenants_allow_lifts_nothing_in_another(db_session: AsyncSession) -> None:
    """F2: rules are read by the request's tenant; another tenant's allow or deny decides nothing here."""
    await _rule(db_session, "web_search", "allow", "Web search may run.", tenant="tenant-b")
    await _rule(db_session, "send_mail", "deny", "No mail.", tenant="tenant-b")
    assert list(await gov.tool_rules.for_tenant(db_session, "tenant-a")) == []
    theirs = gov.ToolRuleCheck(await gov.tool_rules.for_tenant(db_session, "tenant-b"))
    assert [a.pattern for a in theirs.allows()] == ["web_search"]

