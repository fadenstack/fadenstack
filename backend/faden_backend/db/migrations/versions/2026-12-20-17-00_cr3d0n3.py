"""One active credential per machine: its newest.

A machine that joined again before this release kept its earlier credentials, and they kept working.
From this release a rejoin revokes them (``services/nodes/service.py``, ``_provision_node``). This
revision does the same once for what is already there: of each machine's active credentials it keeps
the newest (``issued_at``, then ``id``), revokes the rest, and closes the stream sessions still open on
those. A machine has more than one active credential only after such a rejoin: enrolment makes one, and
a rotation revokes the one it replaces in the same transaction.

If an old copy of the agent kept running and rotating after the rejoin, its credential can be the newest.
The real machine is then refused; it stops (no credential left, no enrolment token) and is joined again
with the install line, which revokes the copy's. ASVS 5.0 V7.4.1.

Downgrade leaves the revocations: a revoked credential is not made valid again.

Revision ID: cr3d0n3
Revises: gr4nt3d
Create Date: 2026-12-20 17:00:00
"""

import sqlalchemy as sa
from alembic import op

revision = "cr3d0n3"
down_revision = "gr4nt3d"
branch_labels = None
depends_on = None

_REVOKE_ALL_BUT_THE_NEWEST = sa.text(
    """
    WITH ranked AS (
        SELECT id, row_number() OVER (PARTITION BY node_id ORDER BY issued_at DESC, id DESC) AS place
        FROM infra_node_credential
        WHERE revoked_at IS NULL AND (expires_at IS NULL OR expires_at > now())
    )
    UPDATE infra_node_credential AS credential
    SET revoked_at = now()
    FROM ranked
    WHERE credential.id = ranked.id AND ranked.place > 1
    RETURNING credential.id
    """,
)

_CLOSE_THEIR_SESSIONS = sa.text(
    "UPDATE infra_node_session SET disconnected_at = now() "
    "WHERE disconnected_at IS NULL AND credential_id = ANY(:revoked)",
)


def upgrade() -> None:
    """Revoke every active credential of a machine but its newest, and close the sessions open on them."""
    bind = op.get_bind()
    revoked = [row[0] for row in bind.execute(_REVOKE_ALL_BUT_THE_NEWEST)]
    if revoked:
        bind.execute(_CLOSE_THEIR_SESSIONS, {"revoked": revoked})


def downgrade() -> None:
    """Nothing: the revocations stay."""
