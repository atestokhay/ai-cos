"""Add evidence table (data-model §4). Immutable.

A task can be accepted only if at least one evidence row exists for it.

Revision ID: 0026
Revises: 0025
"""

from alembic import op

revision: str = "0026"
down_revision: str | None = "0025"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE evidence (
            id         UUID PRIMARY KEY,
            task_id    UUID NOT NULL REFERENCES task(id) ON DELETE RESTRICT,
            kind       TEXT NOT NULL
                           CHECK (kind IN (
                               'test','build','ci_run','diff','review','artifact'
                           )),
            source     TEXT NOT NULL,
            exit_code  INTEGER,
            reference  TEXT NOT NULL,
            hash       TEXT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
    """)
    op.execute("CREATE INDEX idx_evidence_task ON evidence (task_id)")
    # Immutable: no UPDATE or DELETE for any role.
    op.execute("GRANT INSERT, SELECT ON evidence TO worker")
    op.execute("GRANT SELECT ON evidence TO app")


def downgrade() -> None:
    op.execute("REVOKE SELECT ON evidence FROM app")
    op.execute("REVOKE INSERT, SELECT ON evidence FROM worker")
    op.execute("DROP INDEX idx_evidence_task")
    op.execute("DROP TABLE evidence")
