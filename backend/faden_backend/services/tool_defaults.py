"""Core's defaults for the SDKs' own tools, given to a tenant when its tool classes are first opened.

The gateway classifies the SDKs' own tools by the tenant's ``default`` rows in
``llm_gateway_tool_classification`` once the tenant was given them
(``llm_gateway_tool_defaults_seed``), and by the same defaults in its code until then
(gateway ``tool_classes.DEFAULTS``). It never writes them itself. The 0.7.5 gateway
migration seeds the tenants it knows; this seeds any other tenant the first time an admin
opens its tool classes (the console's ``POST .../tool-classes/defaults``), so the admin sees
each default and can change or delete it. A default deleted is not seeded again: the marker
keeps the version given, and two seeds at once take turns (a lock per tenant).

Version 1 is the 0.7.5 migration's, row for row (a test compares them).
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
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
#: Each version's defaults: a tenant given version *n* holds them as rows; a later one comes from here.
DEFAULTS = {1: DEFAULTS_V1}

#: The tenant's rows that hold a default: core's, or one an admin edited (the edit keeps the exact name).
COVERING_SQL = """
SELECT tool_pattern FROM llm_gateway_tool_classification
WHERE tenant_id = :tenant_id AND (origin = 'default' OR (origin = 'admin' AND tool_pattern NOT LIKE '%*%'))
"""
SEEDED_SQL = "SELECT version FROM llm_gateway_tool_defaults_seed WHERE tenant_id = :tenant_id"


def covered(rows: Iterable[str], version: int | None) -> frozenset[str]:
    """The SDK tool names the tenant's defaults cover, as the gateway's ``Classifier.default`` decides.

    A default of a version the tenant was given (*version*, its marker) counts while a row holds it: core's
    ``default`` row, or an admin's rule of that exact name (an edited default). One deleted is not covered,
    so an SDK's declaration of it shows as a proposal. A default of a later version comes from core until
    the tenant is given it.
    """
    given = version or 0
    held = set(rows)
    return frozenset(
        name for v, defaults in DEFAULTS.items() for name, *_ in defaults if v > given or name in held
    )


async def seed(db: Any, tenant_id: str) -> bool:
    """Give *tenant_id* the defaults it was not given yet; whether it got any now. The caller commits.

    A lock per tenant, held to the commit, makes a second seed wait and then find the marker: a default an
    admin deleted in between is not brought back.
    """
    await db.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:key))"), {"key": f"tool_defaults:{tenant_id}"},
    )
    given = (await db.execute(text(SEEDED_SQL), {"tenant_id": tenant_id})).scalar_one_or_none()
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
    return True
