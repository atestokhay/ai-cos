"""Add memory_entry (data-model §7) with PostgreSQL full-text search.

There is no vector database in V1 (architecture §9). `search` is a generated
tsvector over the content.

The worker writes working notes and task history; the founder (app) reviews
entries. Only approved entries are retrieved for agents other than the author.

Revision ID: 0040
Revises: 0039
"""

from alembic import op

revision: str = "0040"
down_revision: str | None = "0039"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE memory_entry (
            id               UUID PRIMARY KEY,
            kind             TEXT NOT NULL
                                 CHECK (kind IN (
                                     'company_policy','department_knowledge',
                                     'project_specification','task_history',
                                     'agent_working_context','lesson'
                                 )),
            scope            TEXT NOT NULL CHECK (scope IN ('company','department','project')),
            scope_id         TEXT,
            content          TEXT NOT NULL,
            source           TEXT NOT NULL CHECK (source <> ''),
            author           TEXT NOT NULL,
            status           TEXT NOT NULL
                                 CHECK (status IN (
                                     'draft','proposed','approved','rejected',
                                     'superseded','expired','unreviewed'
                                 )),
            reviewer         TEXT,
            data_class       TEXT NOT NULL DEFAULT 'project-confidential'
                                 CHECK (data_class IN (
                                     'public','project-confidential','restricted'
                                 )),
            supersedes       UUID REFERENCES memory_entry(id) ON DELETE RESTRICT,
            created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
            last_verified_at TIMESTAMPTZ,
            recheck_at       TIMESTAMPTZ,
            search           tsvector GENERATED ALWAYS AS (to_tsvector('simple', content)) STORED,
            CONSTRAINT ck_memory_scope_id
                CHECK ((scope = 'company') = (scope_id IS NULL))
        )
    """)
    op.execute("CREATE INDEX idx_memory_search ON memory_entry USING GIN (search)")
    op.execute("CREATE INDEX idx_memory_scope ON memory_entry (scope, scope_id, status)")
    op.execute("GRANT INSERT, SELECT ON memory_entry TO worker")
    op.execute("GRANT INSERT, SELECT, UPDATE ON memory_entry TO app")


def downgrade() -> None:
    op.execute("DROP TABLE memory_entry")
