"""The agents ready to create for Fadenstack's apps are never weaker than the apps' released definitions.

``services/agents/templates/`` holds copies of the apps' ``contracts/*.json``. A copy may lag behind its app in
what it offers, but not in what it holds back. For every tool both know, the template's class and approval are at
least the app's. Its approval levels, its PII setting and its server tools are the app's too.

The apps' repositories are not in this checkout, so their values are pinned here, from the released definitions:
faden-agent-chrome v0.3.2 and faden-agent-msoffice v0.3.10, ``contracts/*.json``. When an app release asks for
more, this table and the template change together.
"""

from __future__ import annotations

from typing import Any

import pytest

from faden_backend.services.agents import app_templates

#: Each released tool: its class, and the author's approval after a space when there is one.
RELEASED_TOOLS: dict[str, dict[str, str]] = {
    "browser-assistant": {  # faden-agent-chrome v0.3.2
        "list_context": "read", "get_selection": "read", "read_context": "read", "search_context": "read",
        "highlight_text": "read", "fill_field": "write", "replace_selection": "write",
        "open_page": "destructive always", "search_web": "write always", "copy_to_clipboard": "write",
        "click_element": "destructive always", "navigate_page": "write always", "go_back": "write",
        "press_key": "destructive always", "scroll_page": "read", "wait_for": "read",
        "use_page_tool": "destructive always",
    },
    "word-assistant": {  # faden-agent-msoffice v0.3.10, as the three below
        "list_context": "read", "get_selection": "read", "read_context": "read", "search_context": "read",
        "insert_text": "write", "replace_text": "write", "add_comment": "write", "apply_style": "write",
        "insert_table": "write", "insert_image": "write", "delete_text": "destructive always",
    },
    "excel-assistant": {
        "list_context": "read", "get_selection": "read", "read_context": "read", "search_context": "read",
        "write_cells": "write", "add_sheet": "write", "format_cells": "write", "create_table": "write",
        "create_chart": "write", "clear_cells": "destructive always", "delete_sheet": "destructive always",
    },
    "powerpoint-assistant": {
        "list_context": "read", "get_selection": "read", "read_context": "read", "search_context": "read",
        "get_design": "read", "check_slide": "read", "render_slide": "read", "add_slide": "write",
        "redesign_slide": "write", "set_slide_text": "write", "replace_selection": "write", "set_notes": "write",
        "add_text_box": "write", "add_shape": "write", "add_image": "write", "style_text": "write",
        "move_shape": "write", "set_background": "write", "move_slide": "write",
        "delete_shape": "destructive always", "delete_slide": "destructive always",
    },
    "outlook-assistant": {
        "list_context": "read", "get_selection": "read", "read_context": "read", "search_context": "read",
        "draft_reply": "write", "draft_email": "write", "insert_text": "write", "create_appointment": "write",
        "set_categories": "write", "flag_message": "write", "move_message": "write",
        "delete_message": "destructive always",
    },
}

#: What every released definition sets besides its tools.
RELEASED_APPROVALS = {
    "default_level": "ask",
    "max_level": "auto",
    "standing": None,
    "max_grant_minutes": None,
    "grant_classes": ["read", "write"],
}
RELEASED_PII = {"allow_mode_override": False}
RELEASED_SERVER_TOOLS = ["knowledge_search", "knowledge_open", "current_time"]

#: Least to most. An author's "never" runs a read or write tool unasked; no approval follows the chat's mode;
#: "ask" and "always" ask in every mode, and "always" also every time.
_CLASS_ORDER = ("read", "write", "destructive")
_APPROVAL_ORDER = ("never", None, "ask", "always")

TEMPLATES = {template["id"]: template for template in app_templates.templates()}


def _version(template_id: str) -> dict[str, Any]:
    return TEMPLATES[template_id]["definition"]["version"]


def test_every_template_has_its_released_definition() -> None:
    assert set(TEMPLATES) == set(RELEASED_TOOLS)


@pytest.mark.parametrize("template_id", sorted(RELEASED_TOOLS))
def test_no_tool_is_weaker_than_in_the_app(template_id: str) -> None:
    released = RELEASED_TOOLS[template_id]
    tools = _version(template_id)["host_tool_contract"]
    assert tools, template_id
    for tool in tools:
        name = tool["name"]
        assert name in released, f"{template_id}: {name} is not in the app's released definition"
        tool_class, _, approval = released[name].partition(" ")
        assert _CLASS_ORDER.index(tool["risk"]) >= _CLASS_ORDER.index(tool_class), (template_id, name)
        assert _APPROVAL_ORDER.index(tool.get("approval")) >= _APPROVAL_ORDER.index(approval or None), (
            template_id,
            name,
        )


@pytest.mark.parametrize("template_id", sorted(RELEASED_TOOLS))
def test_the_rest_of_the_definition_is_the_apps(template_id: str) -> None:
    version = _version(template_id)
    assert version["approvals"] == RELEASED_APPROVALS
    assert version["pii"] == RELEASED_PII
    assert version["server_tools"] == RELEASED_SERVER_TOOLS
