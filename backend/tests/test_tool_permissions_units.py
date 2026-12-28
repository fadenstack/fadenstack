"""Tool name patterns (``services/tool_patterns.py``) and the SDK tool review (``services/agents/sdk_tools.py``).

No database: what an admin may write, and how the SDKs' declarations compare with what an admin accepted.
"""

from __future__ import annotations

import ast
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from faden_backend.services import tool_defaults
from faden_backend.services.agents import sdk_tools
from faden_backend.services.tool_patterns import STARS_MAX, check_allow_pattern, check_pattern, check_tenant_id

NOW = datetime(2026, 12, 28, 12, 0, tzinfo=UTC)


@pytest.mark.parametrize("pattern", [
    "read_page", "mcp.github.*", "mcp_github__*", "*", "a:b-c.d_e", "*_read_*", "x" * 128, "*a*b*c*",
    # Plugin tools: <plugin>__<tool>, with hyphens (Desktop's plugins).
    "own-planner__add_task", "notebook__create_note", "own-planner__*",
])
def test_valid_patterns_pass(pattern: str) -> None:
    assert check_pattern(pattern) == pattern


@pytest.mark.parametrize("pattern", [
    "",  # empty
    "x" * 129,  # too long
    "read page",  # a space
    "read_[ab]",  # a set
    "read_?",  # one character
    "**",  # two in a row
    "a**b",
    "*" + "a*" * STARS_MAX,  # one * too many
    "tool\u200b",  # an invisible character
    "rm -rf /",
], ids=["empty", "long", "space", "set", "question", "double", "double-inner", "stars", "invisible", "slash"])
def test_invalid_patterns_are_refused(pattern: str) -> None:
    """F10: length, characters, ``*`` count; no ``?`` or ``[``, so fnmatch never sees a set."""
    with pytest.raises(ValueError, match="tool pattern"):
        check_pattern(pattern)


def test_an_exact_name_has_no_star() -> None:
    assert check_pattern("update_plan", exact=True) == "update_plan"
    with pytest.raises(ValueError, match="exact name"):
        check_pattern("update_*", exact=True)


@pytest.mark.parametrize("pattern", [
    "web_search", "mcp.github.*", "mcp.github.delete_*", "mcp.github.list", "own-planner__*", "own*", "mcpx_*",
])
def test_an_allow_names_its_tools(pattern: str) -> None:
    assert check_allow_pattern(pattern) == pattern


@pytest.mark.parametrize("pattern", ["mcp*", "mcp.*", "mcp.git*", "mcp..*", "mcp.*_*"])
def test_an_allow_for_the_tools_of_many_mcp_servers_is_refused(pattern: str) -> None:
    """F10: before any *, an allow for MCP tools names the whole server (``mcp.<server>.``)."""
    with pytest.raises(ValueError, match="names the server"):
        check_allow_pattern(pattern)


@pytest.mark.parametrize(("tenant", "kept"), [("default", True), ("users", True), ("user:42", False), ("user:", False)])
def test_no_tenant_is_named_as_peoples_own_rules_are_kept(tenant: str, kept: bool) -> None:
    """F2: ``user:<id>`` holds a person's own rules; an admin's rule or class never goes there."""
    if kept:
        assert check_tenant_id(tenant) == tenant
    else:
        with pytest.raises(ValueError, match="never named user:"):
            check_tenant_id(tenant)


@pytest.mark.parametrize("pattern", ["*", "*_*", "*-*", "*.*", "*e*", "*search", "we*", "a*b*c"])
def test_an_allow_for_nearly_every_tool_is_refused(pattern: str) -> None:
    """A pattern that starts with * matches nearly every tool name: its allow would lift nearly every question."""
    with pytest.raises(ValueError, match="names the tools"):
        check_allow_pattern(pattern)


def _manifest(agent: str, *tools: dict[str, Any], version: str = "2.1.0", days: int = 1) -> dict[str, Any]:
    return {
        "agent_id": agent, "app_name": "EPLAN add-in", "app_version": version,
        "manifest": {"app": {"name": "EPLAN add-in"}, "sdk": {"language": "dotnet", "version": "0.3.8"},
                     "sdk_tools": list(tools)},
        "first_seen_at": NOW - timedelta(days=days), "last_seen_at": NOW - timedelta(days=days - 1),
    }


def _accepted(
    agent: str, name: str, tool_class: str, open_world: bool | None = False, updated_at: datetime | None = None,
) -> dict[str, Any]:
    return {"id": f"row-{agent}-{name}", "agent_id": agent, "tool_pattern": name, "tool_class": tool_class,
            "open_world": open_world, "updated_at": updated_at}


def test_declared_tools_are_proposals_until_accepted() -> None:
    reviewed = sdk_tools.review([_manifest("a1", {"name": "update_plan", "class": "read"})], [])
    [tool] = reviewed
    assert (tool.agent_id, tool.name, tool.status, tool.declared_class) == ("a1", "update_plan", "proposed", "read")
    assert tool.acceptable is False, "no SDK tool can be accepted in this version (sdk_tools.ACCEPTING)"
    assert tool.declared_by == ["dotnet 0.3.8"]
    assert tool.accepted_id is None


def test_the_riskiest_proposal_counts_and_a_riskier_one_shows_as_changed() -> None:
    manifests = [
        _manifest("a1", {"name": "update_plan", "class": "read"}, days=2),
        _manifest("a1", {"name": "update_plan", "class": "write", "open_world": True}, days=1),
    ]
    [tool] = sdk_tools.review(manifests, [_accepted("a1", "update_plan", "read")])
    assert (tool.declared_class, tool.declared_open_world, tool.status) == ("write", True, "changed")
    assert tool.variants_disagree is True

    [same] = sdk_tools.review(manifests[:1], [_accepted("a1", "update_plan", "read")])
    assert (same.status, same.variants_disagree) == ("accepted", False)


def test_the_variants_of_an_app_version_are_one_set_and_an_older_version_no_longer_counts() -> None:
    """The SDK declares only the tools of the run (0.3.7): each variant is its own manifest, read by name together."""
    delegate = {"name": "delegate", "class": "write"}
    plan = {"name": "update_plan", "class": "read"}
    manifests = [
        _manifest("a1", plan, version="2.2.0", days=1),  # delegation off on this computer
        _manifest("a1", plan, delegate, version="2.2.0", days=2),
        _manifest("a1", {**plan, "class": "destructive"}, {"name": "ask_person"}, version="2.1.0", days=5),
    ]
    reviewed = {t.name: t for t in sdk_tools.review(manifests, [])}
    assert sorted(reviewed) == ["delegate", "update_plan"], "the union of 2.2.0's variants; 2.1.0 is gone"
    assert (reviewed["update_plan"].declared_class, reviewed["update_plan"].variants_disagree) == ("read", False)
    assert reviewed["delegate"].apps == ["EPLAN add-in 2.2.0"]


def test_variants_that_disagree_show_the_stricter_proposal_and_are_flagged() -> None:
    manifests = [
        _manifest("a1", {"name": "web_lookup", "class": "read", "open_world": False}, days=1),
        _manifest("a1", {"name": "web_lookup", "class": "write", "open_world": True}, days=2),
    ]
    [tool] = sdk_tools.review(manifests, [])
    assert (tool.declared_class, tool.declared_open_world, tool.variants_disagree) == ("write", True, True)


def test_an_accept_holds_and_a_later_proposal_of_another_class_is_a_new_proposal() -> None:
    """The admin's class stays; a manifest first seen after the accept with another class flags it, nothing more."""
    accepted_at = NOW - timedelta(days=3)
    before = _manifest("a1", {"name": "delegate", "class": "write"}, days=4)
    [tool] = sdk_tools.review([before], [_accepted("a1", "delegate", "destructive", updated_at=accepted_at)])
    assert (tool.status, tool.accepted_class) == ("accepted", "destructive"), "the admin's stricter class stands"

    lower = _manifest("a1", {"name": "delegate", "class": "read"}, days=1)
    [tool] = sdk_tools.review([lower, before], [_accepted("a1", "delegate", "destructive", updated_at=accepted_at)])
    assert (tool.status, tool.accepted_class) == ("changed", "destructive")

    accepted_again = NOW
    [tool] = sdk_tools.review([lower, before], [_accepted("a1", "delegate", "destructive", updated_at=accepted_again)])
    assert tool.status == "accepted", "accepting again confirms"


def test_acceptance_is_per_agent_and_an_undeclared_acceptance_is_listed() -> None:
    reviewed = sdk_tools.review(
        [_manifest("a1", {"name": "update_plan", "class": "read"})],
        [_accepted("a2", "update_plan", "read"), _accepted("a1", "ask_person", "read")],
    )
    by_key = {(t.agent_id, t.name): t for t in reviewed}
    assert by_key[("a1", "update_plan")].status == "proposed", "accepted for another agent only"
    assert by_key[("a2", "update_plan")].declared is False
    assert by_key[("a1", "ask_person")].declared is False
    assert sdk_tools.declared_by_current_app(reviewed, "a1", "update_plan") is not None
    assert sdk_tools.declared_by_current_app(reviewed, "a2", "update_plan") is None, "nothing to accept"
    assert sdk_tools.declared_by_current_app(reviewed, "a1", "ask_person") is None


_MIGRATION = (
    Path(__file__).resolve().parents[2]
    / "gateway/faden_gateway/db/migrations/versions/2026-12-28-12-00_t00ld3f5.py"
)


def test_the_console_seeds_what_the_gateway_migration_seeds() -> None:
    """F8: the defaults the console gives a tenant are the 0.7.5 migration's, row for row."""
    tree = ast.parse(_MIGRATION.read_text(encoding="utf-8"))
    [value] = [
        node.value for node in tree.body
        if isinstance(node, ast.Assign) and any(getattr(t, "id", None) == "_DEFAULTS_V1" for t in node.targets)
    ]
    assert ast.literal_eval(value) == tool_defaults.DEFAULTS_V1


_DEFAULT_NAMES = frozenset(name for name, *_ in tool_defaults.DEFAULTS_V1)


def test_the_defaults_cover_their_names_until_one_is_deleted() -> None:
    """Not seeded: core's code covers all five. Seeded: a row covers each, core's or an admin's edit of it."""
    assert tool_defaults.covered([], None) == _DEFAULT_NAMES
    assert tool_defaults.covered(_DEFAULT_NAMES, 1) == _DEFAULT_NAMES
    assert tool_defaults.covered(_DEFAULT_NAMES - {"web_search"}, 1) == _DEFAULT_NAMES - {"web_search"}
    assert tool_defaults.covered(["update_plan"], 1) == frozenset(), "an SDK tool is never a default"


def test_a_declared_default_is_no_proposal_unless_the_admin_deleted_it() -> None:
    """The SDKs declare all their own tools: the defaults' names are the defaults' to classify."""
    manifests = [_manifest(
        "a1", {"name": "web_search", "class": "read", "open_world": True}, {"name": "update_plan", "class": "read"},
    )]
    not_seeded = sdk_tools.review(manifests, [], tool_defaults.covered([], None))
    assert [t.name for t in not_seeded] == ["update_plan"]
    seeded = sdk_tools.review(manifests, [], tool_defaults.covered(_DEFAULT_NAMES, 1))
    assert [t.name for t in seeded] == ["update_plan"]
    deleted = sdk_tools.review(manifests, [], tool_defaults.covered(_DEFAULT_NAMES - {"web_search"}, 1))
    assert [(t.name, t.status) for t in deleted] == [("update_plan", "proposed"), ("web_search", "proposed")]
    assert sdk_tools.declared_by_current_app(seeded, "a1", "web_search") is None, "nothing to accept"


def test_a_manifest_without_sdk_tools_proposes_nothing() -> None:
    row = _manifest("a1")
    row["manifest"].pop("sdk_tools")
    assert sdk_tools.review([row], []) == []
