"""Grant SELECT on run to app.

The gateway (app role) checks a tool call against the lease: the run must be
the live run of a job leased by the calling worker, and the task is read from
that job. Neither the model nor the caller chooses which task a tool reads.

Revision ID: 0032
Revises: 0031
"""

from alembic import op

revision: str = "0032"
down_revision: str | None = "0031"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.execute("GRANT SELECT ON run TO app")


def downgrade() -> None:
    op.execute("REVOKE SELECT ON run FROM app")
