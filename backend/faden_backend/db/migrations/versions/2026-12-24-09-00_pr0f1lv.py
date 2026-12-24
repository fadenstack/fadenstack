"""A machine profile's revision, and the revision each machine confirmed holding.

A profile goes to its machines on assign, edit, unassign and delete, with a revision
(``services/nodes/service.py``, ``profile_revision``). ``infra_node_profile.revision`` starts at 1 and
each saved change the machine holds raises it. ``infra_node.profile_applied`` is the revision the
machine's agent last confirmed (``"<profile id>:<revision>"``, or ``"none"`` with no profile); empty
until it confirms one. The console shows a profile as applied on a machine when the two match.

Downgrade drops both columns.

Revision ID: pr0f1lv
Revises: 4ctk3vt
Create Date: 2026-12-24 09:00:00
"""

import sqlalchemy as sa
from alembic import op

revision = "pr0f1lv"
down_revision = "4ctk3vt"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add the profile's revision and the machine's confirmed revision."""
    op.add_column(
        "infra_node_profile",
        sa.Column("revision", sa.Integer(), nullable=False, server_default=sa.text("1")),
    )
    op.add_column("infra_node", sa.Column("profile_applied", sa.String(80), nullable=True))


def downgrade() -> None:
    """Drop both columns."""
    op.drop_column("infra_node", "profile_applied")
    op.drop_column("infra_node_profile", "revision")
