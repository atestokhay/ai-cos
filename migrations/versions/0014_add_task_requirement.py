"""Add task_requirement many-to-many join table.

requirement_id is stored as a plain UUID column with no FK constraint — the
Requirement table does not exist in Group 1. The FK will be added when that
schema is created.

Revision ID: 0014
Revises: 0013
"""

from alembic import op

revision: str = "0014"
down_revision: str | None = "0013"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE task_requirement (
            task_id        UUID NOT NULL REFERENCES task(id) ON DELETE CASCADE,
            requirement_id UUID NOT NULL,
            PRIMARY KEY (task_id, requirement_id)
        )
    """)
    op.execute("GRANT SELECT ON task_requirement TO worker")


def downgrade() -> None:
    op.execute("REVOKE SELECT ON task_requirement FROM worker")
    op.execute("DROP TABLE task_requirement")
