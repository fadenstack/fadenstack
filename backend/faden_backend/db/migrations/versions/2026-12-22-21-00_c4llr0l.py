"""LLM Calls for administrators and auditors only: built-in operator and viewer lose ``llm.graph:read``.

The built-in ``auditor`` role gets it at the next start, when the built-in roles are seeded. Roles an
organisation made itself are not touched.

Revision ID: c4llr0l
Revises: p41rv14
Create Date: 2026-12-22 21:00:00
"""

from alembic import op

revision = "c4llr0l"
down_revision = "p41rv14"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Take ``llm.graph:read`` from the built-in operator and viewer roles."""
    op.execute(
        """
        DELETE FROM role_permissions AS rp
        USING roles AS r, permissions AS p
        WHERE rp.role_id = r.id AND rp.permission_id = p.id
          AND r.name IN ('viewer', 'operator') AND r.is_builtin
          AND p.resource = 'llm.graph' AND p.action = 'read'
        """,
    )


def downgrade() -> None:
    """Nothing: the roles' permission is not given back."""
