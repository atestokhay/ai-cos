"""Validate FK from job.pinned_agent_version to agent_version.id.

VALIDATE CONSTRAINT uses SHARE UPDATE EXCLUSIVE and does not block reads or
writes.

Revision ID: 0030
Revises: 0029
"""

from alembic import op

revision: str = "0030"
down_revision: str | None = "0029"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.execute("ALTER TABLE job VALIDATE CONSTRAINT fk_job_pinned_agent_version")


def downgrade() -> None:
    # The constraint is dropped by the 0029 downgrade.
    pass
