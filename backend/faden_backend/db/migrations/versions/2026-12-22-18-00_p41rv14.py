"""Pairing an app: ``agent_pairings.requester_via_proxy``.

Whether the app's request to start a pairing may have come through a proxy that nobody named
(``services/agents/pairing.py``, ``compare_networks``). The console then cannot tell the app's network from the
person's, and asks for the typed code. A pairing started before this revision has no value, which counts as
"cannot tell"; pairings live ten minutes, so this touches only those open during the upgrade.

Downgrade drops the column: the comparison is then as before this revision.

Revision ID: p41rv14
Revises: cr3d0n3
Create Date: 2026-12-22 18:00:00
"""

import sqlalchemy as sa
from alembic import op

revision = "p41rv14"
down_revision = "cr3d0n3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("agent_pairings", sa.Column("requester_via_proxy", sa.Boolean(), nullable=True))


def downgrade() -> None:
    op.drop_column("agent_pairings", "requester_via_proxy")
