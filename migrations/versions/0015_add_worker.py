"""Add worker table.

Revision ID: 0015
Revises: 0014
"""

from alembic import op

revision: str = "0015"
down_revision: str | None = "0014"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE worker (
            id             UUID PRIMARY KEY,
            hostname       TEXT NOT NULL,
            pid            INTEGER NOT NULL,
            state          TEXT NOT NULL DEFAULT 'idle'
                               CHECK (state IN ('idle','busy','draining','dead')),
            registered_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
            last_heartbeat TIMESTAMPTZ NOT NULL DEFAULT now()
        )
    """)
    op.execute("GRANT SELECT, INSERT, UPDATE ON worker TO worker")


def downgrade() -> None:
    op.execute("REVOKE SELECT, INSERT, UPDATE ON worker FROM worker")
    op.execute("DROP TABLE worker")
