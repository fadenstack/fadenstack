"""Closed usage days: each day's usage figures, frozen once the gateway's rollups for it are final.

The usage page answers from these alone (``services/usage/closed.py``, ``closed_figures.py``). They hold no
person and no figure about fewer than 5 people. A background loop fills them, from the oldest day of the
daily rollups on its first run.

Downgrade drops both tables; the page then answers from the live rollups as before.

Revision ID: fr0z3nd
Revises: c4llr0l
Create Date: 2026-12-22 23:00:00
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "fr0z3nd"
down_revision = "c4llr0l"
branch_labels = None
depends_on = None

_COUNTS = (
    "requests", "failed", "refused", "input_tokens", "cached_input_tokens", "output_tokens",
    "reasoning_tokens",
)


def _counts() -> list[sa.Column]:
    return [sa.Column(name, sa.BigInteger(), nullable=False, server_default="0") for name in _COUNTS]


def upgrade() -> None:
    """Create the closed days and their units."""
    op.create_table(
        "usage_closed_day",
        sa.Column("day", sa.Date(), primary_key=True),
        sa.Column("time_zone", sa.String(64), nullable=False),
        sa.Column("counted", sa.Boolean(), nullable=False),
        sa.Column("people", sa.Integer(), nullable=False, server_default="0"),
        *_counts(),
        sa.Column("cost", postgresql.JSONB(), nullable=False, server_default="{}"),
        sa.Column("small", postgresql.JSONB(), nullable=False, server_default="{}"),
        sa.Column("hours_kept", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("frozen_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_table(
        "usage_closed_unit",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column(
            "day", sa.Date(), sa.ForeignKey("usage_closed_day.day", ondelete="CASCADE"), nullable=False,
        ),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("key", sa.Text(), nullable=True),
        sa.Column("path", postgresql.ARRAY(sa.String(128)), nullable=True),
        sa.Column("rank", sa.Integer(), nullable=True),
        sa.Column("people", sa.Integer(), nullable=False),
        sa.Column("most", sa.Integer(), nullable=True),
        sa.Column("people_upto", sa.Integer(), nullable=True),
        sa.Column("conversations", sa.Integer(), nullable=True),
        *_counts(),
        sa.Column("cost", postgresql.JSONB(), nullable=False, server_default="{}"),
    )
    op.create_index("ix_usage_closed_unit_day_kind", "usage_closed_unit", ["day", "kind"])


def downgrade() -> None:
    """Drop both tables."""
    op.drop_index("ix_usage_closed_unit_day_kind", table_name="usage_closed_unit")
    op.drop_table("usage_closed_unit")
    op.drop_table("usage_closed_day")
