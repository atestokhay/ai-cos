"""Add task.revision_round.

Counts completed revision rounds. A task may be sent back for revision at most
twice (business-rules §6.1); the CHECK makes a third round unrepresentable.
No grant changes: task state is written by the worker role only.

Revision ID: 0023
Revises: 0022
"""

from alembic import op

revision: str = "0023"
down_revision: str | None = "0022"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.execute("""
        ALTER TABLE task
            ADD COLUMN revision_round INTEGER NOT NULL DEFAULT 0
            CONSTRAINT ck_task_revision_round CHECK (revision_round BETWEEN 0 AND 2)
    """)


def downgrade() -> None:
    op.execute("ALTER TABLE task DROP COLUMN revision_round")
