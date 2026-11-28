"""Add task table.

project_id is stored as a plain UUID column with no FK constraint — the Project
table does not exist in Group 1. The application layer enforces project linkage
until the FK is added in a future migration.

Revision ID: 0013
Revises: 0012
"""

from alembic import op

revision: str = "0013"
down_revision: str | None = "0012"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE task (
            id                  UUID PRIMARY KEY,
            project_id          UUID,
            department          TEXT NOT NULL,
            state               TEXT NOT NULL DEFAULT 'proposed'
                                    CHECK (state IN (
                                        'proposed','ready','running','in_review',
                                        'accepted','blocked','revision',
                                        'failed','cancelled'
                                    )),
            acceptance_criteria TEXT NOT NULL DEFAULT '',
            deadline            TIMESTAMPTZ,
            budget_envelope     NUMERIC(18, 8),
            parent_task_id      UUID REFERENCES task(id) ON DELETE RESTRICT,
            created_at          TIMESTAMPTZ NOT NULL DEFAULT now()
        )
    """)
    op.execute("CREATE INDEX idx_task_state ON task (state)")
    op.execute(
        "CREATE INDEX idx_task_project ON task (project_id) WHERE project_id IS NOT NULL"
    )
    op.execute("GRANT SELECT, UPDATE ON task TO worker")
    # app creates tasks so it can enqueue jobs (job.task_id is a NOT NULL FK).
    op.execute("GRANT INSERT, SELECT ON task TO app")


def downgrade() -> None:
    op.execute("REVOKE INSERT, SELECT ON task FROM app")
    op.execute("REVOKE SELECT, UPDATE ON task FROM worker")
    op.execute("DROP INDEX idx_task_project")
    op.execute("DROP INDEX idx_task_state")
    op.execute("DROP TABLE task")
