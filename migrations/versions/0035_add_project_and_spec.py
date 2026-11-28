"""Add project and spec_version (data-model §3).

spec_version is insert-only: the founder's text is stored verbatim with its
hash and never changed; an amendment is a new version. No role has UPDATE or
DELETE on it.

Revision ID: 0035
Revises: 0034
"""

from alembic import op

revision: str = "0035"
down_revision: str | None = "0034"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE project (
            id            UUID PRIMARY KEY,
            name          TEXT NOT NULL,
            business_line TEXT NOT NULL DEFAULT '',
            status        TEXT NOT NULL DEFAULT 'analysis'
                              CHECK (status IN (
                                  'analysis','clarification','awaiting_approval',
                                  'in_progress','completed','paused','cancelled'
                              )),
            spending_cap  NUMERIC(18, 8),
            owner         TEXT NOT NULL,
            created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
            CONSTRAINT uq_project_name UNIQUE (name)
        )
    """)
    op.execute("""
        CREATE TABLE spec_version (
            id                UUID PRIMARY KEY,
            project_id        UUID NOT NULL REFERENCES project(id) ON DELETE RESTRICT,
            number            INTEGER NOT NULL CHECK (number >= 1),
            text              TEXT NOT NULL,
            hash              TEXT NOT NULL,
            parent_version_id UUID REFERENCES spec_version(id) ON DELETE RESTRICT,
            author            TEXT NOT NULL,
            created_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
            CONSTRAINT uq_spec_version_number UNIQUE (project_id, number)
        )
    """)
    op.execute("GRANT INSERT, SELECT, UPDATE ON project TO app")
    op.execute("GRANT SELECT, UPDATE ON project TO worker")
    op.execute("GRANT INSERT, SELECT ON spec_version TO app")
    op.execute("GRANT SELECT ON spec_version TO worker")


def downgrade() -> None:
    op.execute("REVOKE SELECT ON spec_version FROM worker")
    op.execute("REVOKE INSERT, SELECT ON spec_version FROM app")
    op.execute("REVOKE SELECT, UPDATE ON project FROM worker")
    op.execute("REVOKE INSERT, SELECT, UPDATE ON project FROM app")
    op.execute("DROP TABLE spec_version")
    op.execute("DROP TABLE project")
