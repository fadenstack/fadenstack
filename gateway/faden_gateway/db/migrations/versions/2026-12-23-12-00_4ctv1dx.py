"""0.7.5: indexes on the apps' events, by day and by kind.

- ``ix_agent_client_event_created_at``: the console counts each closed usage day's events per agent and kind.
- ``ix_agent_client_event_type_created_at``: it finds the plain-http switches not yet in its audit log, by kind
  and time, every few minutes.

Without them, both read the whole table, which keeps every event.

Revision ID: 4ctv1dx
Revises: tr4c3st3ps
Create Date: 2026-12-23 12:00:00
"""

from alembic import op

revision = "4ctv1dx"
down_revision = "tr4c3st3ps"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add the two indexes."""
    op.create_index("ix_agent_client_event_created_at", "agent_client_event", ["created_at"])
    op.create_index("ix_agent_client_event_type_created_at", "agent_client_event", ["type", "created_at"])


def downgrade() -> None:
    """Drop them again."""
    op.drop_index("ix_agent_client_event_type_created_at", table_name="agent_client_event")
    op.drop_index("ix_agent_client_event_created_at", table_name="agent_client_event")
