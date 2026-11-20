"""Add department table (data-model §2) and the five active departments.

manager_agent_id is the department's Manager agent. The department key is the
text already stored in task.department and agent.department.

Revision ID: 0034
Revises: 0033
"""

from alembic import op

revision: str = "0034"
down_revision: str | None = "0033"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE department (
            key              TEXT PRIMARY KEY,
            name             TEXT NOT NULL,
            goals            TEXT NOT NULL DEFAULT '',
            manager_agent_id UUID REFERENCES agent(id) ON DELETE RESTRICT,
            paused           BOOLEAN NOT NULL DEFAULT false,
            created_at       TIMESTAMPTZ NOT NULL DEFAULT now()
        )
    """)
    op.execute("""
        INSERT INTO department (key, name) VALUES
            ('engineering', 'Engineering'),
            ('cybersecurity', 'Cybersecurity'),
            ('creative_design', 'Creative & Design'),
            ('business', 'Business'),
            ('marketing', 'Marketing')
    """)
    op.execute("GRANT SELECT, UPDATE ON department TO app")
    op.execute("GRANT SELECT ON department TO worker")


def downgrade() -> None:
    op.execute("REVOKE SELECT ON department FROM worker")
    op.execute("REVOKE SELECT, UPDATE ON department FROM app")
    op.execute("DROP TABLE department")
