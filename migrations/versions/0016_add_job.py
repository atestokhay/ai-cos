"""Add job table.

idx_job_claimable: partial index on run_after WHERE state = 'queued' — used by
the atomic claim query to efficiently find the next available job.

idx_job_recovery: partial index on lease_expiry WHERE state IN ('leased','running')
— used by the recovery scan to find expired leases without a full-table scan. A
running job holds a lease too, so both states are covered.

pinned_agent_version is a plain nullable UUID with no FK constraint — the
AgentVersion table does not exist yet. The FK is added with that schema.

app enqueues jobs (INSERT, SELECT); worker only claims and updates them.

Revision ID: 0016
Revises: 0015
"""

from alembic import op

revision: str = "0016"
down_revision: str | None = "0015"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE job (
            id                   UUID PRIMARY KEY,
            task_id              UUID NOT NULL REFERENCES task(id) ON DELETE RESTRICT,
            type                 TEXT NOT NULL,
            state                TEXT NOT NULL DEFAULT 'queued'
                                     CHECK (state IN (
                                         'queued','leased','running',
                                         'succeeded','failed','dead','cancelled'
                                     )),
            attempt_count        INTEGER NOT NULL DEFAULT 0,
            max_attempts         INTEGER NOT NULL DEFAULT 3,
            idempotency_key      TEXT NOT NULL,
            run_after            TIMESTAMPTZ NOT NULL DEFAULT now(),
            off_peak_preference  BOOLEAN NOT NULL DEFAULT false,
            pinned_agent_version UUID,
            fencing_generation   INTEGER NOT NULL DEFAULT 0,
            lease_expiry         TIMESTAMPTZ,
            worker_id            UUID REFERENCES worker(id) ON DELETE SET NULL,
            created_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
            CONSTRAINT uq_job_idempotency_key UNIQUE (idempotency_key)
        )
    """)
    op.execute(
        "CREATE INDEX idx_job_claimable ON job (run_after) WHERE state = 'queued'"
    )
    op.execute(
        "CREATE INDEX idx_job_recovery ON job (lease_expiry) "
        "WHERE state IN ('leased','running')"
    )
    op.execute("GRANT SELECT, UPDATE ON job TO worker")
    op.execute("GRANT INSERT, SELECT ON job TO app")


def downgrade() -> None:
    op.execute("REVOKE INSERT, SELECT ON job FROM app")
    op.execute("REVOKE SELECT, UPDATE ON job FROM worker")
    op.execute("DROP INDEX idx_job_recovery")
    op.execute("DROP INDEX idx_job_claimable")
    op.execute("DROP TABLE job")
