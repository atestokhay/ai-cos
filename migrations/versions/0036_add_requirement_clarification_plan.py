"""Add requirement, clarification and plan (data-model §3).

A requirement whose quote is not found verbatim in the spec text is stored as
an assumption. plan.approval_id points at an approval row; there is no FK
because the approval table belongs to the governance role alone.

The planning run (worker) writes these rows; the founder (app) answers
clarifications. Requirements are never updated or deleted.

Revision ID: 0036
Revises: 0035
"""

from alembic import op

revision: str = "0036"
down_revision: str | None = "0035"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE requirement (
            id              UUID PRIMARY KEY,
            spec_version_id UUID NOT NULL REFERENCES spec_version(id) ON DELETE RESTRICT,
            text            TEXT NOT NULL,
            kind            TEXT NOT NULL CHECK (kind IN ('quoted','assumption')),
            quote           TEXT,
            anchor_start    INTEGER,
            status          TEXT NOT NULL DEFAULT 'open'
                                CHECK (status IN ('open','met','unmet')),
            created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
            CONSTRAINT ck_requirement_quote
                CHECK ((kind = 'quoted') = (quote IS NOT NULL AND anchor_start IS NOT NULL))
        )
    """)
    op.execute("CREATE INDEX idx_requirement_spec ON requirement (spec_version_id)")
    op.execute("""
        CREATE TABLE plan (
            id                 UUID PRIMARY KEY,
            project_id         UUID NOT NULL REFERENCES project(id) ON DELETE RESTRICT,
            spec_version_id    UUID NOT NULL REFERENCES spec_version(id) ON DELETE RESTRICT,
            brief              TEXT NOT NULL,
            task_graph         JSONB NOT NULL,
            task_graph_version INTEGER NOT NULL DEFAULT 1,
            budget_envelope    NUMERIC(18, 8),
            estimates          JSONB NOT NULL DEFAULT '{}'::jsonb,
            status             TEXT NOT NULL DEFAULT 'proposed'
                                   CHECK (status IN (
                                       'proposed','awaiting_approval','approved',
                                       'rejected','applied','superseded'
                                   )),
            approval_id        UUID,
            -- The analysis job that produced the plan; one plan per job.
            job_id             UUID UNIQUE,
            created_at         TIMESTAMPTZ NOT NULL DEFAULT now()
        )
    """)
    op.execute("CREATE INDEX idx_plan_project ON plan (project_id)")
    op.execute("""
        CREATE TABLE clarification (
            id                        UUID PRIMARY KEY,
            project_id                UUID NOT NULL REFERENCES project(id) ON DELETE RESTRICT,
            question                  TEXT NOT NULL,
            blocking                  BOOLEAN NOT NULL DEFAULT true,
            answer                    TEXT,
            resulting_spec_version_id UUID REFERENCES spec_version(id) ON DELETE RESTRICT,
            job_id                    UUID,
            created_at                TIMESTAMPTZ NOT NULL DEFAULT now(),
            answered_at               TIMESTAMPTZ
        )
    """)
    op.execute("CREATE INDEX idx_clarification_project ON clarification (project_id)")
    op.execute("GRANT INSERT, SELECT ON requirement TO worker")
    op.execute("GRANT SELECT ON requirement TO app")
    op.execute("GRANT INSERT, SELECT, UPDATE ON plan TO worker")
    op.execute("GRANT SELECT ON plan TO app")
    op.execute("GRANT INSERT, SELECT ON clarification TO worker")
    op.execute("GRANT SELECT, UPDATE ON clarification TO app")


def downgrade() -> None:
    op.execute("DROP TABLE clarification")
    op.execute("DROP TABLE plan")
    op.execute("DROP TABLE requirement")
