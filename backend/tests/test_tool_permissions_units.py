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
from faden_backend.services.tool_patterns import STARS_MAX, check_pattern, only_stars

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


def test_only_stars() -> None:
    assert only_stars("*") is True
    assert only_stars("mcp.*") is False


def _manifest(agent: str, *tools: dict[str, Any], version: str = "2.1.0", days: int = 1) -> dict[str, Any]:
    return {
        "agent_id": agent, "app_name": "EPLAN add-in", "app_version": version,
        "manifest": {"app": {"name": "EPLAN add-in"}, "sdk": {"language": "dotnet", "version": "0.3.8"},
                     "sdk_tools": list(tools)},
        "first_seen_at": NOW - timedelta(days=days), "last_seen_at": NOW - timedelta(days=days - 1),
    }


def _accepted(agent: str, name: str, tool_class: str, open_world: bool | None = False) -> dict[str, Any]:
    return {"id": f"row-{agent}-{name}", "agent_id": agent, "tool_pattern": name, "tool_class": tool_class,
            "open_world": open_world}


def test_declared_tools_are_proposals_until_accepted() -> None:
    reviewed = sdk_tools.review([_manifest("a1", {"name": "update_plan", "class": "read"})], [])
    [tool] = reviewed
    assert (tool.agent_id, tool.name, tool.status, tool.declared_class) == ("a1", "update_plan", "proposed", "read")
    assert tool.declared_by == ["dotnet 0.3.8"]
    assert tool.accepted_id is None


def test_the_riskiest_proposal_counts_and_a_riskier_one_shows_as_changed() -> None:
    manifests = [
        _manifest("a1", {"name": "update_plan", "class": "read"}),
        _manifest("a1", {"name": "update_plan", "class": "write", "open_world": True}, version="2.2.0"),
    ]
    [tool] = sdk_tools.review(manifests, [_accepted("a1", "update_plan", "read")])
    assert (tool.declared_class, tool.declared_open_world, tool.status) == ("write", True, "changed")
    assert tool.apps == ["EPLAN add-in 2.1.0", "EPLAN add-in 2.2.0"]

    [same] = sdk_tools.review(manifests[:1], [_accepted("a1", "update_plan", "read")])
    assert same.status == "accepted"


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
