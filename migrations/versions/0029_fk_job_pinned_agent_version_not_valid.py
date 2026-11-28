"""Add NOT VALID FK from job.pinned_agent_version to agent_version.id.

The column was a plain nullable UUID (migration 0016) because agent_version did
not exist. Every job that names a version predates this table, so existing
non-NULL values cannot be valid: they are cleared first. Validation follows in
0030.

Revision ID: 0029
Revises: 0028
"""

from alembic import op

revision: str = "0029"
down_revision: str | None = "0028"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.execute("UPDATE job SET pinned_agent_version = NULL WHERE pinned_agent_version IS NOT NULL")
    op.execute("""
        ALTER TABLE job
            ADD CONSTRAINT fk_job_pinned_agent_version
            FOREIGN KEY (pinned_agent_version) REFERENCES agent_version(id)
            ON DELETE RESTRICT
            NOT VALID
    """)


def downgrade() -> None:
    op.execute("ALTER TABLE job DROP CONSTRAINT fk_job_pinned_agent_version")
