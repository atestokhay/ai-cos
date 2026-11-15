"""Add run and step tables.

run.fencing_generation is copied from job.fencing_generation at claim time and
is immutable thereafter — it is the stale-write guard for all worker mutations
on the run row.

step is append-only: worker has SELECT and INSERT but not UPDATE or DELETE.
step.result stores the step's result so a re-claimed job can return it without
executing the step again (idempotent effects).

Revision ID: 0017
Revises: 0016
"""

from alembic import op

revision: str = "0017"
down_revision: str | None = "0016"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE run (
            id                 UUID PRIMARY KEY,
            job_id             UUID NOT NULL REFERENCES job(id) ON DELETE RESTRICT,
            worker_id          UUID REFERENCES worker(id) ON DELETE SET NULL,
            fencing_generation INTEGER NOT NULL,
            state              TEXT NOT NULL DEFAULT 'queued'
                                   CHECK (state IN (
                                       'queued','leased','running',
                                       'succeeded','failed','timed_out',
                                       'cancelled','lost'
                                   )),
            started_at         TIMESTAMPTZ,
            ended_at           TIMESTAMPTZ,
            steps_used         INTEGER NOT NULL DEFAULT 0,
            tokens             INTEGER NOT NULL DEFAULT 0,
            cost               NUMERIC(18, 8),
            created_at         TIMESTAMPTZ NOT NULL DEFAULT now()
        )
    """)
    op.execute("CREATE INDEX idx_run_job_id ON run (job_id)")

    op.execute("""
        CREATE TABLE step (
            id                   UUID PRIMARY KEY,
            run_id               UUID NOT NULL REFERENCES run(id) ON DELETE RESTRICT,
            sequence             INTEGER NOT NULL,
            kind                 TEXT NOT NULL
                                     CHECK (kind IN ('model_call','tool_call')),
            request_hash         TEXT NOT NULL,
            redacted_result_ref  TEXT,
            usage                JSONB,
            result               JSONB,
            created_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
            CONSTRAINT uq_step_run_sequence UNIQUE (run_id, sequence)
        )
    """)

    op.execute("GRANT SELECT, INSERT, UPDATE ON run TO worker")
    # step is append-only; worker has no UPDATE or DELETE.
    op.execute("GRANT SELECT, INSERT ON step TO worker")


def downgrade() -> None:
    op.execute("REVOKE SELECT, INSERT ON step FROM worker")
    op.execute("REVOKE SELECT, INSERT, UPDATE ON run FROM worker")
    op.execute("DROP TABLE step")
    op.execute("DROP INDEX idx_run_job_id")
    op.execute("DROP TABLE run")
