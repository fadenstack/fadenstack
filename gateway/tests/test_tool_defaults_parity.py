"""Core's tool defaults as data (``tool_classes.DEFAULTS``, ``ClassRules.for_tenant``, migration ``t00ld3f5``).

Upgrading loosens nothing: a tenant's seeded defaults give every tool, in every mode and beside every other
source of a class, the decision the ``SDK_TOOLS`` constant gave in 0.7.4.1. An SDK's tool counts only once an
admin accepted it, for that agent and that exact name (ASVS 5.0 V8.3.1).
"""

from __future__ import annotations

import importlib.util
import itertools
from pathlib import Path

import pytest
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from faden_gateway.db.models.gateway import ToolClassification, ToolDefaultsSeed, ToolRule
from faden_gateway.services.gateway import tool_classes as tc

M, C, D = tc.ToolMode, tc.ToolClass, tc.Decision

_MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "faden_gateway/db/migrations/versions/2026-12-28-12-00_t00ld3f5.py"
)


def _seeded_rows(tenant_rules: tuple[tc.ClassRule, ...] = ()) -> tc.TenantRules:
    """The rows a freshly seeded tenant holds: core's defaults version 1, plus *tenant_rules*."""
    defaults = (
        tc.ClassRule(name, cls.value, open_world, "default") for name, (cls, open_world) in tc.SDK_TOOLS.items()
    )
    return tc.TenantRules((*tenant_rules, *defaults), seeded=True)


#: Every SDK tool, the held-back one, one the SDKs may bring later, and one nobody knows.
_NAMES = (*tc.SDK_TOOLS, tc.SDK_RUN_SKILL_SCRIPT, "update_plan", "some_mcp_tool")
#: What else may classify a tool: nothing, an admin's rule, the agent's contract (each risk), an author's approval.
_CONTEXTS = (
    {},
    {"rules": (tc.ClassRule("*", "destructive"),)},
    {"rules": (tc.ClassRule("web_*", "read", open_world=False),)},
    {"contract": "read"},
    {"contract": "write"},
    {"contract": "destructive"},
    {"contract": ""},
    {"approval": "never"},
    {"approval": "ask"},
    {"approval": "always"},
)


def _pair(name: str, context: dict) -> tuple[tc.Classifier, tc.Classifier]:
    rules = context.get("rules", ())
    contract = {name: context["contract"]} if "contract" in context else None
    approvals = {name: context["approval"]} if "approval" in context else None
    before = tc.Classifier(rules=rules, contract=contract, approvals=approvals)  # 0.7.4.1: the constant
    after = tc.Classifier(rules=_seeded_rows(rules), contract=contract, approvals=approvals, agent_id="agent-1")
    return before, after


@pytest.mark.parametrize(("name", "context", "mode"), list(itertools.product(_NAMES, _CONTEXTS, list(M))))
def test_seeded_defaults_decide_as_the_constant_did(name: str, context: dict, mode: tc.ToolMode) -> None:
    """F8: every tool x mode x class source -- the same class, source, open-world mark and decision."""
    before, after = _pair(name, context)
    old, new = before.classify(name), after.classify(name)
    assert (new.tool_class, new.source, new.open_world, new.approval) == (
        old.tool_class, old.source, old.open_world, old.approval,
    )
    assert tc.decide(mode, new) is tc.decide(mode, old)


def test_the_migration_seeds_the_constant_row_for_row() -> None:
    """The migration keeps its own copy of version 1; it must be the 0.7.4.1 constant."""
    spec = importlib.util.spec_from_file_location("t00ld3f5", _MIGRATION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    seeded = {name: (C(cls), open_world) for name, cls, open_world, _note in vars(module)["_DEFAULTS_V1"]}
    assert seeded == dict(tc.SDK_TOOLS)
    assert dict(tc.DEFAULTS[1]) == dict(tc.SDK_TOOLS)


def test_web_search_stays_open_world_whatever_its_row_says() -> None:
    """The open-world mark of the SDKs' web search is a code floor, not data."""
    rows = tc.TenantRules((tc.ClassRule("web_search", "read", False, "default"),), seeded=True)
    assert tc.Classifier(rules=rows).classify("web_search").open_world is True
    assert tc.decide(M.ASK, tc.Classifier(rules=rows).classify("web_search")) is D.ASK


def test_a_deleted_default_leaves_the_tool_unknown() -> None:
    """A seeded tenant without the row: the admin deleted it, so the tool is unknown and asks."""
    rows = tc.TenantRules(
        (r for r in _seeded_rows() if r.pattern != "find_tool"), seeded=True,
    )
    found = tc.Classifier(rules=rows).classify("find_tool")
    assert (found.tool_class, found.source) == (C.UNKNOWN, "none")
    assert tc.decide(M.ASK, found) is D.ASK
    assert tc.decide(M.READ_ONLY, found) is D.HIDDEN


def test_an_edited_default_is_the_admins_rule() -> None:
    """A default changed in the console becomes an ``admin`` row: it is tried first, before the contract."""
    rows = _seeded_rows((tc.ClassRule("find_tool", "write"),))
    found = tc.Classifier(rules=rows, contract={"find_tool": "read"}).classify("find_tool")
    assert (found.tool_class, found.source) == (C.WRITE, "rule")


def test_the_defaults_cover_a_name_until_deleted_also_when_edited() -> None:
    """The profile lists a default while core's defaults classify it: not seeded, seeded, or edited by an admin."""
    assert tc.Classifier().covers("find_tool"), "not seeded: core's code"
    assert tc.Classifier(rules=_seeded_rows()).covers("find_tool")
    edited = tc.TenantRules(
        (tc.ClassRule("find_tool", "write"), *(r for r in _seeded_rows() if r.pattern != "find_tool")), seeded=True,
    )
    assert tc.Classifier(rules=edited).covers("find_tool"), "an edited default keeps its exact name"
    deleted = tc.TenantRules((r for r in _seeded_rows() if r.pattern != "find_tool"), seeded=True)
    assert not tc.Classifier(rules=deleted).covers("find_tool")
    assert "find_tool" not in {t["name"] for t in tc.sdk_tools_of(tc.Classifier(rules=deleted))}
    assert "find_tool" in {t["name"] for t in tc.sdk_tools_of(tc.Classifier(rules=edited))}
    assert not tc.Classifier(rules=_seeded_rows((tc.ClassRule("find_*", "read"),))).covers("update_plan")


def test_an_accepted_sdk_tool_counts_for_nothing_in_this_version() -> None:
    """F1, F13: an ``sdk`` row, inserted by hand, classifies nothing: another tool may carry the name."""
    rows = _seeded_rows((tc.ClassRule("delegate", "write", False, "sdk", "agent-1"),))
    found = tc.Classifier(rules=rows, agent_id="agent-1").classify("delegate")
    assert (found.tool_class, found.source) == (C.UNKNOWN, "none")
    assert tc.accepted_sdk_tools(rows, "agent-1") == frozenset()
    assert "delegate" not in {t["name"] for t in tc.sdk_tools_of(tc.Classifier(rules=rows, agent_id="agent-1"))}


def test_an_accepted_sdk_tool_counts_for_its_agent_and_name_only(monkeypatch: pytest.MonkeyPatch) -> None:
    """F1, F9, the mechanism kept for later: bound to the agent and the exact name; else unknown."""
    monkeypatch.setattr(tc, "SDK_ACCEPTED_COUNTS", True)
    accepted = tc.ClassRule("update_plan", "read", False, "sdk", "agent-1")
    rows = _seeded_rows((accepted,))
    mine = tc.Classifier(rules=rows, agent_id="agent-1").classify("update_plan")
    assert (mine.tool_class, mine.source) == (C.READ, "declared")
    assert tc.decide(M.ASK, mine) is D.RUN
    assert tc.Classifier(rules=rows, agent_id="agent-2").classify("update_plan").tool_class is C.UNKNOWN
    assert tc.Classifier(rules=rows).classify("update_plan").tool_class is C.UNKNOWN, "no agent"
    assert tc.Classifier(rules=rows, agent_id="agent-1").classify("update_plans").tool_class is C.UNKNOWN
    assert tc.Classifier(rules=_seeded_rows(), agent_id="agent-1").classify("update_plan").tool_class is C.UNKNOWN
    # The agent's contract still has the word before an accepted SDK tool, as it had before the defaults.
    found = tc.Classifier(rules=rows, agent_id="agent-1", contract={"update_plan": "write"}).classify("update_plan")
    assert found.tool_class is C.WRITE


async def _seed(db: AsyncSession, tenant: str, version: int = 1) -> None:
    """A tenant as the 0.7.5 migration (or the console) leaves it: version 1's rows and the marker."""
    for name, (cls, open_world) in tc.DEFAULTS[version].items():
        db.add(ToolClassification(
            tenant_id=tenant, tool_pattern=name, tool_class=cls.value, open_world=open_world, priority=1000,
            origin="default",
        ))
    db.add(ToolDefaultsSeed(tenant_id=tenant, version=version))
    await db.flush()


@pytest.mark.anyio
async def test_a_seeded_tenant_reads_its_rows_and_a_deleted_default_stays_deleted(db_session: AsyncSession) -> None:
    """The gateway reads the rows and the marker; it writes nothing on the way of a request."""
    tenant = "tenant-seed-check"
    tc.class_rules.invalidate()
    try:
        await _seed(db_session, tenant)
        rules = await tc.class_rules.for_tenant(db_session, tenant)
        assert (rules.seeded, rules.version) == (True, tc.DEFAULTS_VERSION)
        defaults = {r.pattern: (C(r.tool_class), r.open_world) for r in rules if r.origin == "default"}
        assert defaults == dict(tc.SDK_TOOLS)
        # C2: no tool rule is seeded: no allow lifts the open-world ask until an admin sets one.
        count = await db_session.scalar(select(func.count()).select_from(ToolRule).where(ToolRule.tenant_id == tenant))
        assert count == 0
        assert tc.decide(M.ASK, tc.Classifier(rules=rules).classify("web_search")) is D.ASK

        await db_session.execute(delete(ToolClassification).where(
            ToolClassification.tenant_id == tenant, ToolClassification.tool_pattern == "find_tool",
        ))
        tc.class_rules.invalidate()
        again = await tc.class_rules.for_tenant(db_session, tenant)
        assert "find_tool" not in {r.pattern for r in again}
        assert tc.Classifier(rules=again).classify("find_tool").tool_class is C.UNKNOWN
        listed = {t["name"] for t in tc.sdk_tools_of(tc.Classifier(rules=again))}
        assert listed == set(tc.SDK_TOOLS) - {"find_tool"}
    finally:
        tc.class_rules.invalidate()


@pytest.mark.anyio
async def test_a_tenant_not_seeded_classifies_as_before_and_is_not_written(db_session: AsyncSession) -> None:
    """F7, F8: no marker, so the code's defaults stand in -- and the gateway seeds nothing itself."""
    tenant = "tenant-not-seeded"
    tc.class_rules.invalidate()
    try:
        rules = await tc.class_rules.for_tenant(db_session, tenant)
        assert rules.seeded is False
        found = tc.Classifier(rules=rules).classify("find_tool")
        assert (found.tool_class, found.source) == (C.READ, "sdk")
        rows = await db_session.scalar(
            select(func.count()).select_from(ToolClassification).where(ToolClassification.tenant_id == tenant),
        )
        assert rows == 0
        assert await db_session.get(ToolDefaultsSeed, tenant) is None
    finally:
        tc.class_rules.invalidate()


def test_a_later_defaults_version_stands_in_until_seeded(monkeypatch: pytest.MonkeyPatch) -> None:
    """A version the tenant was not given yet: the code's word for its tools; the seeded version's rows stay."""
    monkeypatch.setattr(tc, "DEFAULTS", {**tc.DEFAULTS, 2: {"update_plan": (C.READ, False)}})
    rows = tc.TenantRules((r for r in _seeded_rows() if r.pattern != "find_tool"), version=1)
    classifier = tc.Classifier(rules=rows)
    assert classifier.classify("update_plan").tool_class is C.READ
    assert classifier.classify("find_tool").tool_class is C.UNKNOWN, "deleted from version 1"


# -- 0.7.4.1 as it was: a copy, so a later change to the table cannot move both sides of the test ----------------

#: v0.7.4.1 ``tool_classes._TABLE``, Bypass as Auto (what Bypass runs beyond Auto is a grant's to cover).
_TABLE_0741 = {
    M.OFF: dict.fromkeys(C, D.HIDDEN),
    M.READ_ONLY: {C.READ: D.RUN, C.WRITE: D.HIDDEN, C.DESTRUCTIVE: D.HIDDEN, C.UNKNOWN: D.HIDDEN},
    M.ASK: {C.READ: D.RUN, C.WRITE: D.ASK, C.DESTRUCTIVE: D.ASK, C.UNKNOWN: D.ASK},
    M.AUTO: {C.READ: D.RUN, C.WRITE: D.RUN, C.DESTRUCTIVE: D.ASK, C.UNKNOWN: D.ASK},
    M.BYPASS: {C.READ: D.RUN, C.WRITE: D.RUN, C.DESTRUCTIVE: D.ASK, C.UNKNOWN: D.ASK},
}
#: v0.7.4.1 ``tool_classes.SDK_TOOLS``.
_SDK_TOOLS_0741 = {
    "find_tool": (C.READ, False), "load_skill": (C.READ, False), "read_skill_resource": (C.READ, False),
    "web_search": (C.READ, True), "read_result": (C.READ, False),
}


def _decide_0741(mode: tc.ToolMode, tool_class: tc.ToolClass, approval: str | None, open_world: bool) -> tc.Decision:
    """v0.7.4.1 ``decide``, written out: the table, the author's ``approval``, then the open-world question."""
    decision = _TABLE_0741[mode][tool_class]
    if decision is D.HIDDEN:
        return decision
    if approval in ("always", "ask"):
        return D.ASK
    if approval == "never" and tool_class in (C.READ, C.WRITE):
        return D.RUN
    if decision is D.RUN and open_world and mode in (M.READ_ONLY, M.ASK):
        return D.ASK
    return decision


@pytest.mark.parametrize(
    ("mode", "tool_class", "approval", "open_world"),
    list(itertools.product(list(M), list(C), (None, "never", "ask", "always"), (False, True))),
)
def test_without_an_allow_every_call_decides_as_in_0741(
    mode: tc.ToolMode, tool_class: tc.ToolClass, approval: str | None, open_world: bool,
) -> None:
    """F8 against a copy of 0.7.4.1's table: without an admin's allow, ``permit`` is 0.7.4.1's ``decide``."""
    rules = (tc.ClassRule("the_tool", tool_class.value, open_world=open_world),) if tool_class is not C.UNKNOWN else ()
    classifier = tc.Classifier(
        rules=rules, approvals={"the_tool": approval} if approval else None,
        annotations={"the_tool": {"openWorldHint": open_world}},
    )
    found = tc.permit(mode, classifier, "the_tool")
    assert found.lifted_by is None
    assert found.decision is _decide_0741(mode, tool_class, approval, open_world)


def test_core_defaults_are_0741s_sdk_tools() -> None:
    """F8: version 1 of core's defaults is a copy of 0.7.4.1's constant, name for name."""
    assert dict(tc.DEFAULTS[1]) == _SDK_TOOLS_0741
