"""0.7.5: tool rules that allow, per agent, and the user's own.

- ``llm_gateway_tool_rule`` gets ``scope`` (``tenant``: an admin's rule, every row so far; ``user``: a
  person's own rule, which may only ask first or deny), ``user_id`` for a user's rule, ``agent_id`` for a
  rule that holds for one agent only, ``disabled_reason``, and who made and last changed a rule.
- A person's rule keeps ``tenant_id`` ``user:<user_id>`` (``ck_tool_rule_user_tenant``), a value no tenant has:
  0.7.4.1 reads rules by tenant alone and knows no ``scope``, so run against this database it never takes a
  person's rule for an admin's rule of the whole tenant.
- ``allow`` now lifts the mode's question for read and write tools. Before 0.7.5 an ``allow`` row changed
  nothing, so every such row is switched off here (``disabled_reason`` ``legacy_allow``): no decision loosens
  on upgrade. An admin switches one on again in the console.

Revision ID: t00lru1e5
Revises: t00ld3f5
Create Date: 2026-12-28 13:00:00
"""

import sqlalchemy as sa
from alembic import op

revision = "t00lru1e5"
down_revision = "t00ld3f5"
branch_labels = None
depends_on = None

#: Every ``allow`` row from before 0.7.5 goes off: it changed nothing then, and would lift questions now.
SWITCH_OFF_LEGACY_ALLOW = (
    "UPDATE llm_gateway_tool_rule SET enabled = false, disabled_reason = 'legacy_allow' "
    "WHERE action = 'allow' AND enabled = true"
)


def upgrade() -> None:
    """Add the columns and checks, and switch off the old ``allow`` rows."""
    op.add_column(
        "llm_gateway_tool_rule", sa.Column("scope", sa.String(8), nullable=False, server_default="tenant"),
    )
    op.add_column("llm_gateway_tool_rule", sa.Column("user_id", sa.String(128), nullable=True))
    op.add_column("llm_gateway_tool_rule", sa.Column("agent_id", sa.String(128), nullable=True))
    op.add_column("llm_gateway_tool_rule", sa.Column("disabled_reason", sa.String(32), nullable=True))
    op.add_column("llm_gateway_tool_rule", sa.Column("created_by", sa.String(128), nullable=True))
    op.add_column("llm_gateway_tool_rule", sa.Column("updated_by", sa.String(128), nullable=True))
    op.create_check_constraint("ck_tool_rule_scope", "llm_gateway_tool_rule", "scope IN ('tenant', 'user')")
    op.create_check_constraint(
        "ck_tool_rule_user", "llm_gateway_tool_rule",
        "(scope = 'user') = (user_id IS NOT NULL) "
        "AND (scope <> 'user' OR action IN ('deny', 'approval_required'))",
    )
    op.create_check_constraint(
        "ck_tool_rule_user_tenant", "llm_gateway_tool_rule", "scope <> 'user' OR tenant_id = 'user:' || user_id",
    )
    op.create_index("ix_tool_rule_user", "llm_gateway_tool_rule", ["scope", "user_id"])
    op.execute(SWITCH_OFF_LEGACY_ALLOW)


def downgrade() -> None:
    """Drop users' rules, the checks and the columns; the old ``allow`` rows stay off."""
    op.execute("DELETE FROM llm_gateway_tool_rule WHERE scope = 'user'")
    op.drop_index("ix_tool_rule_user", table_name="llm_gateway_tool_rule")
    op.drop_constraint("ck_tool_rule_user_tenant", "llm_gateway_tool_rule", type_="check")
    op.drop_constraint("ck_tool_rule_user", "llm_gateway_tool_rule", type_="check")
    op.drop_constraint("ck_tool_rule_scope", "llm_gateway_tool_rule", type_="check")
    for column in ("updated_by", "created_by", "disabled_reason", "agent_id", "user_id", "scope"):
        op.drop_column("llm_gateway_tool_rule", column)
