"""Add task.owner_agent_id (data-model §3: the agent responsible for the task).

Nullable: a task has no owner until it is assigned. Dispatch pins the owner's
active agent_version on the task's job; a task without an owner is not
dispatched.

Revision ID: 0031
Revises: 0030
"""

from alembic import op

revision: str = "0031"
down_revision: str | None = "0030"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE task ADD COLUMN owner_agent_id UUID "
        "REFERENCES agent(id) ON DELETE RESTRICT"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE task DROP COLUMN owner_agent_id")
