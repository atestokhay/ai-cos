"""Add record table (typed records exchanged about a task).

kind accepts every record kind named in data-model §4. status is written once,
with the row: 'recorded' (no state effect), 'applied' (it caused a task
transition) or 'rejected' (it broke a rule, e.g. reviewing one's own work).
Rows are never updated, so the table is append-only and rejected attempts
leave a trace.

run_id is nullable: a record is normally written by a run, but the runtime
also writes records (ReviewRequest) outside any run.

Revision ID: 0025
Revises: 0024
"""

from alembic import op

revision: str = "0025"
down_revision: str | None = "0024"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE record (
            id         UUID PRIMARY KEY,
            task_id    UUID NOT NULL REFERENCES task(id) ON DELETE RESTRICT,
            run_id     UUID REFERENCES run(id) ON DELETE RESTRICT,
            kind       TEXT NOT NULL
                           CHECK (kind IN (
                               'task_assignment','report','blocked','review_request',
                               'review_result','escalation','proposal'
                           )),
            payload    JSONB NOT NULL,
            sender     TEXT NOT NULL,
            receiver   TEXT,
            status     TEXT NOT NULL
                           CHECK (status IN ('recorded','applied','rejected')),
            created_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
    """)
    op.execute("CREATE INDEX idx_record_task_kind ON record (task_id, kind)")
    # Append-only: no UPDATE or DELETE for any role.
    op.execute("GRANT INSERT, SELECT ON record TO worker")
    op.execute("GRANT SELECT ON record TO app")


def downgrade() -> None:
    op.execute("REVOKE SELECT ON record FROM app")
    op.execute("REVOKE INSERT, SELECT ON record FROM worker")
    op.execute("DROP INDEX idx_record_task_kind")
    op.execute("DROP TABLE record")
