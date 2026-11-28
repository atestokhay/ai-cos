"""Add agent table (data-model §2).

id is the agent's stable identity. department and manager are plain text with
no FK: the Department table and the manager relationship do not exist yet.

app creates agent definitions; worker reads them. No role may UPDATE or DELETE.

Revision ID: 0027
Revises: 0026
"""

from alembic import op

revision: str = "0027"
down_revision: str | None = "0026"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE agent (
            id         UUID PRIMARY KEY,
            role       TEXT NOT NULL,
            department TEXT NOT NULL,
            manager    TEXT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
    """)
    op.execute("GRANT INSERT, SELECT ON agent TO app")
    op.execute("GRANT SELECT ON agent TO worker")


def downgrade() -> None:
    op.execute("REVOKE SELECT ON agent FROM worker")
    op.execute("REVOKE INSERT, SELECT ON agent FROM app")
    op.execute("DROP TABLE agent")
