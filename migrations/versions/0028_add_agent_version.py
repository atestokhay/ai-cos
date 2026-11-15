"""Add agent_version table (data-model §2).

requested_tools is what the definition asks for; actual authority comes from
governance policy (effective tools = requested ∩ granted). At most one version
per agent is active.

A version is inserted with its status and never changed: no role has UPDATE.
Activating or retiring a version is an L2 change needing independent review,
and that flow does not exist yet.

golden_task_result is a nullable placeholder until the Evaluation Engine exists.

Revision ID: 0028
Revises: 0027
"""

from alembic import op

revision: str = "0028"
down_revision: str | None = "0027"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE agent_version (
            id                  UUID PRIMARY KEY,
            agent_id            UUID NOT NULL REFERENCES agent(id) ON DELETE RESTRICT,
            instructions        TEXT NOT NULL,
            playbook_references JSONB NOT NULL DEFAULT '[]'::jsonb,
            requested_tools     TEXT[] NOT NULL DEFAULT '{}',
            tier                TEXT NOT NULL
                                    CHECK (tier IN ('fast','reason','deep')),
            status              TEXT NOT NULL DEFAULT 'draft'
                                    CHECK (status IN ('draft','active','retired')),
            golden_task_result  JSONB,
            created_at          TIMESTAMPTZ NOT NULL DEFAULT now()
        )
    """)
    op.execute(
        "CREATE UNIQUE INDEX uq_agent_version_one_active "
        "ON agent_version (agent_id) WHERE status = 'active'"
    )
    op.execute("GRANT INSERT, SELECT ON agent_version TO app")
    op.execute("GRANT SELECT ON agent_version TO worker")


def downgrade() -> None:
    op.execute("REVOKE SELECT ON agent_version FROM worker")
    op.execute("REVOKE INSERT, SELECT ON agent_version FROM app")
    op.execute("DROP INDEX uq_agent_version_one_active")
    op.execute("DROP TABLE agent_version")
