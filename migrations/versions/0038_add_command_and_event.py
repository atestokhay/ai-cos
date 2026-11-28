"""Add command and event tables.

command: a founder command as a typed record (architecture §11). The API
stores it; the worker's Orchestrator step processes it.

event: an append-only feed of state changes (data-model §4: type, subject,
payload). It drives live updates. `handled` exists for the outbox role the
data model names; nothing consumes it yet.

Revision ID: 0038
Revises: 0037
"""

from alembic import op

revision: str = "0038"
down_revision: str | None = "0037"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE command (
            id         UUID PRIMARY KEY,
            type       TEXT NOT NULL
                           CHECK (type IN (
                               'new_project','amend_project','answer_clarification',
                               'question','control'
                           )),
            project_id UUID REFERENCES project(id) ON DELETE RESTRICT,
            payload    JSONB NOT NULL,
            status     TEXT NOT NULL DEFAULT 'received'
                           CHECK (status IN ('received','processed','rejected')),
            result     JSONB,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            processed_at TIMESTAMPTZ
        )
    """)
    op.execute("CREATE INDEX idx_command_status ON command (status, created_at)")
    op.execute("""
        CREATE TABLE event (
            id         BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            type       TEXT NOT NULL,
            subject    TEXT NOT NULL,
            payload    JSONB NOT NULL DEFAULT '{}'::jsonb,
            handled    BOOLEAN NOT NULL DEFAULT false,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
    """)
    op.execute("GRANT INSERT, SELECT ON command TO app")
    op.execute("GRANT SELECT, UPDATE ON command TO worker")
    op.execute("GRANT INSERT, SELECT ON event TO app")
    op.execute("GRANT INSERT ON event TO worker")


def downgrade() -> None:
    op.execute("DROP TABLE event")
    op.execute("DROP TABLE command")
