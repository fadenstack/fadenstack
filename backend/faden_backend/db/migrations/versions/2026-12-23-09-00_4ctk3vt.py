"""Other people's app events as counts: per closed day, agent and kind, frozen when the day closes.

An agent's Activity tab shows the events of people other than its viewer only as these counts, where at least
k people sent that kind that day (``services/usage/closed_events.py``). A row is kept only for 5 people or
more. ``usage_closed_day.events_kept`` marks the days whose events were counted; days closed before this
revision show no counts.

Downgrade drops the table and the column.

Revision ID: 4ctk3vt
Revises: fr0z3nd
Create Date: 2026-12-23 09:00:00
"""

import sqlalchemy as sa
from alembic import op

revision = "4ctk3vt"
down_revision = "fr0z3nd"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add the counts table and the day's mark."""
    op.add_column(
        "usage_closed_day",
        sa.Column("events_kept", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.create_table(
        "agent_closed_event",
        sa.Column(
            "day", sa.Date(), sa.ForeignKey("usage_closed_day.day", ondelete="CASCADE"), primary_key=True,
        ),
        sa.Column("agent_id", sa.String(64), primary_key=True),
        sa.Column("kind", sa.String(64), primary_key=True),
        sa.Column("people", sa.Integer(), nullable=False),
        sa.Column("events", sa.Integer(), nullable=False),
    )


def downgrade() -> None:
    """Drop the table and the column."""
    op.drop_table("agent_closed_event")
    op.drop_column("usage_closed_day", "events_kept")
