"""0.7.3: the request log keeps the request's steps, as the console's trace shows them.

- ``llm_gateway_request_log.steps``: what the gateway did for the request, in order -- each step's kind,
  status, timing and the few attributes its kind may keep (``services/gateway/trace_steps.py``), never prompt,
  answer or tool text. Rows made before keep it empty; the console shows them from their other fields.

Revision ID: tr4c3st3ps
Revises: p1cunch3
Create Date: 2026-12-11 12:00:00
"""

import sqlalchemy as sa
from alembic import op

revision = "tr4c3st3ps"
down_revision = "p1cunch3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add the column."""
    op.add_column("llm_gateway_request_log", sa.Column("steps", sa.JSON(), nullable=True))


def downgrade() -> None:
    """Drop it again."""
    op.drop_column("llm_gateway_request_log", "steps")
