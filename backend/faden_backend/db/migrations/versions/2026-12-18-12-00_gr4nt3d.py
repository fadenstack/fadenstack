"""When a role or a team membership was given.

``user_roles``, ``group_roles`` and ``user_groups`` get ``created_at``. The administrator notice
``admin_role_without_right`` uses it: a review of an account counts only when it is newer than the account's
newest hold of the ``admin`` role, directly or through a team, so a role given again is told again. Rows that
exist before this revision get the time of the upgrade.

Revision ID: gr4nt3d
Revises: 0ffsw1t
Create Date: 2026-12-18 12:00:00
"""

import sqlalchemy as sa
from alembic import op

revision = "gr4nt3d"
down_revision = "0ffsw1t"
branch_labels = None
depends_on = None

_TABLES = ("user_roles", "group_roles", "user_groups")


def upgrade() -> None:
    """Add ``created_at`` to the three tables."""
    for table in _TABLES:
        op.add_column(
            table,
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        )


def downgrade() -> None:
    """Drop ``created_at`` again."""
    for table in reversed(_TABLES):
        op.drop_column(table, "created_at")
