"""Add task_dependency.

A row means task_id may not become ready until depends_on_task_id is accepted.
Cycles are rejected by the application before insert; the CHECK only rules out
a task depending on itself.

app creates dependencies together with tasks; worker reads them for the gate.

Revision ID: 0024
Revises: 0023
"""

from alembic import op

revision: str = "0024"
down_revision: str | None = "0023"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE task_dependency (
            task_id            UUID NOT NULL REFERENCES task(id) ON DELETE CASCADE,
            depends_on_task_id UUID NOT NULL REFERENCES task(id) ON DELETE RESTRICT,
            created_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
            PRIMARY KEY (task_id, depends_on_task_id),
            CONSTRAINT ck_task_dependency_not_self CHECK (task_id <> depends_on_task_id)
        )
    """)
    op.execute(
        "CREATE INDEX idx_task_dependency_depends_on ON task_dependency (depends_on_task_id)"
    )
    op.execute("GRANT INSERT, SELECT ON task_dependency TO app")
    op.execute("GRANT SELECT ON task_dependency TO worker")


def downgrade() -> None:
    op.execute("REVOKE SELECT ON task_dependency FROM worker")
    op.execute("REVOKE INSERT, SELECT ON task_dependency FROM app")
    op.execute("DROP INDEX idx_task_dependency_depends_on")
    op.execute("DROP TABLE task_dependency")
