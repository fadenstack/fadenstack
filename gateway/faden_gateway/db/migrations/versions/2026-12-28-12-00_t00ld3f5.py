"""0.7.5: the SDKs' own tools as data -- seeded defaults and accepted SDK declarations.

- ``llm_gateway_tool_classification`` gets ``origin`` (``admin`` for every row so far, ``default`` for core's
  seeded word on the SDKs' tools, ``sdk`` for an SDK's tool an admin accepted for one agent), ``agent_id`` and
  ``declared_by`` for ``sdk`` rows, and who made and last changed a row.
- ``llm_gateway_tool_defaults_seed`` keeps which version of the defaults each tenant was given, so a default an
  admin deleted is not seeded again.
- Every tenant known here gets defaults version 1: the gateway's former ``SDK_TOOLS`` constant, row for row. They
  are tried where the constant was (after the agent's contract), so every tool keeps its class (no decision
  changes on upgrade). A tenant first seen later is seeded when an admin first opens its tool classes in the
  console; until then the gateway uses the same defaults from its code.

Revision ID: t00ld3f5
Revises: 4ctv1dx
Create Date: 2026-12-28 12:00:00
"""

import uuid

import sqlalchemy as sa
from alembic import op

revision = "t00ld3f5"
down_revision = "4ctv1dx"
branch_labels = None
depends_on = None

#: Defaults version 1, as the gateway's ``SDK_TOOLS`` held them in 0.7.4.1: name, class, open-world, note.
#: Kept here as written, so the migration seeds the same rows whatever the code says later.
_DEFAULTS_V1 = (
    ("find_tool", "read", False, "The SDKs' tool search: switches the client's own tools on."),
    ("load_skill", "read", False, "Loads one of the person's own skills on the device."),
    ("read_skill_resource", "read", False, "Reads a file of one of the person's own skills."),
    ("web_search", "read", True, "A web search from the device: the query leaves the organisation."),
    ("read_result", "read", False, "Reads back an earlier tool result of the same conversation."),
)
_PRIORITY = 1000


def upgrade() -> None:
    """Add the columns, the seed table, and seed every known tenant."""
    op.add_column(
        "llm_gateway_tool_classification",
        sa.Column("origin", sa.String(16), nullable=False, server_default="admin"),
    )
    op.add_column("llm_gateway_tool_classification", sa.Column("agent_id", sa.String(128), nullable=True))
    op.add_column("llm_gateway_tool_classification", sa.Column("declared_by", sa.String(64), nullable=True))
    op.add_column("llm_gateway_tool_classification", sa.Column("created_by", sa.String(128), nullable=True))
    op.add_column("llm_gateway_tool_classification", sa.Column("updated_by", sa.String(128), nullable=True))
    op.create_check_constraint(
        "ck_tool_class_origin", "llm_gateway_tool_classification", "origin IN ('admin', 'default', 'sdk')",
    )
    op.create_check_constraint(
        "ck_tool_class_sdk_agent", "llm_gateway_tool_classification", "(origin = 'sdk') = (agent_id IS NOT NULL)",
    )
    op.create_index(
        "uq_tool_class_default", "llm_gateway_tool_classification", ["tenant_id", "tool_pattern"], unique=True,
        postgresql_where=sa.text("origin = 'default'"),
    )
    op.create_index(
        "uq_tool_class_sdk", "llm_gateway_tool_classification", ["tenant_id", "agent_id", "tool_pattern"],
        unique=True, postgresql_where=sa.text("origin = 'sdk'"),
    )
    op.create_table(
        "llm_gateway_tool_defaults_seed",
        sa.Column("tenant_id", sa.String(128), primary_key=True),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("seeded_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    bind = op.get_bind()
    tenants = {"default"} | {
        row[0] for row in bind.execute(sa.text(
            "SELECT tenant_id FROM llm_gateway_tool_classification "
            "UNION SELECT tenant_id FROM llm_gateway_tool_rule "
            "UNION SELECT tenant_id FROM agent_client_manifest "
            "UNION SELECT tenant_id FROM approval_grant",
        ))
        if row[0]
    }
    insert_default = sa.text(
        "INSERT INTO llm_gateway_tool_classification "
        "(id, tenant_id, tool_pattern, tool_class, open_world, note, priority, origin, created_at, updated_at) "
        "VALUES (:id, :tenant_id, :name, :tool_class, :open_world, :note, :priority, 'default', NOW(), NOW()) "
        "ON CONFLICT DO NOTHING",
    )
    mark = sa.text(
        "INSERT INTO llm_gateway_tool_defaults_seed (tenant_id, version, seeded_at) VALUES (:tenant_id, 1, NOW()) "
        "ON CONFLICT (tenant_id) DO NOTHING",
    )
    for tenant_id in sorted(tenants):
        for name, tool_class, open_world, note in _DEFAULTS_V1:
            bind.execute(insert_default, {
                "id": uuid.uuid4(), "tenant_id": tenant_id, "name": name, "tool_class": tool_class,
                "open_world": open_world, "note": note, "priority": _PRIORITY,
            })
        bind.execute(mark, {"tenant_id": tenant_id})


def downgrade() -> None:
    """Drop the seeded and accepted rows, the seed table and the columns."""
    op.execute("DELETE FROM llm_gateway_tool_classification WHERE origin IN ('default', 'sdk')")
    op.drop_table("llm_gateway_tool_defaults_seed")
    op.drop_index("uq_tool_class_sdk", table_name="llm_gateway_tool_classification")
    op.drop_index("uq_tool_class_default", table_name="llm_gateway_tool_classification")
    op.drop_constraint("ck_tool_class_sdk_agent", "llm_gateway_tool_classification", type_="check")
    op.drop_constraint("ck_tool_class_origin", "llm_gateway_tool_classification", type_="check")
    for column in ("updated_by", "created_by", "declared_by", "agent_id", "origin"):
        op.drop_column("llm_gateway_tool_classification", column)
