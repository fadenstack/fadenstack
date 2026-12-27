"""Core's defaults for the SDKs' own tools, given to a tenant when its tool classes are first opened.

The gateway classifies the SDKs' own tools by the tenant's ``default`` rows in
``llm_gateway_tool_classification`` once the tenant was given them
(``llm_gateway_tool_defaults_seed``), and by the same defaults in its code until then
(gateway ``tool_classes.DEFAULTS``). It never writes them itself. The 0.7.5 gateway
migration seeds the tenants it knows; this seeds any other tenant the first time an admin
opens its tool classes, so the admin sees each default and can change or delete it.
A default deleted is not seeded again: the marker keeps the version given.

Version 1 is the 0.7.5 migration's, row for row (a test compares them).
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import text

#: Name, class, open-world, note: the gateway's former ``SDK_TOOLS``, as the 0.7.5 migration seeds them.
DEFAULTS_V1 = (
    ("find_tool", "read", False, "The SDKs' tool search: switches the client's own tools on."),
    ("load_skill", "read", False, "Loads one of the person's own skills on the device."),
    ("read_skill_resource", "read", False, "Reads a file of one of the person's own skills."),
    ("web_search", "read", True, "A web search from the device: the query leaves the organisation."),
    ("read_result", "read", False, "Reads back an earlier tool result of the same conversation."),
)
VERSION = 1
PRIORITY = 1000


async def seed(db: Any, tenant_id: str) -> bool:
    """Give *tenant_id* the defaults it was not given yet; whether it got any now. Commits on *db*."""
    given = (
        await db.execute(
            text("SELECT version FROM llm_gateway_tool_defaults_seed WHERE tenant_id = :tenant_id"),
            {"tenant_id": tenant_id},
        )
    ).scalar_one_or_none()
    if given is not None and given >= VERSION:
        return False
    for name, tool_class, open_world, note in DEFAULTS_V1:
        await db.execute(
            text(
                "INSERT INTO llm_gateway_tool_classification (id, tenant_id, tool_pattern, "
                "tool_class, open_world, note, priority, origin, created_at, updated_at) "
                "VALUES (:id, :tenant_id, :name, :tool_class, :open_world, :note, :priority, "
                "'default', NOW(), NOW()) ON CONFLICT DO NOTHING",
            ),
            {
                "id": uuid.uuid4(),
                "tenant_id": tenant_id,
                "name": name,
                "tool_class": tool_class,
                "open_world": open_world,
                "note": note,
                "priority": PRIORITY,
            },
        )
    await db.execute(
        text(
            "INSERT INTO llm_gateway_tool_defaults_seed (tenant_id, version, seeded_at) "
            "VALUES (:tenant_id, :version, NOW()) ON CONFLICT (tenant_id) DO UPDATE "
            "SET version = GREATEST(llm_gateway_tool_defaults_seed.version, EXCLUDED.version)",
        ),
        {"tenant_id": tenant_id, "version": VERSION},
    )
    await db.commit()
    return True
