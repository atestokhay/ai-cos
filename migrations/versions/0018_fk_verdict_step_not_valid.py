"""Add NOT VALID FK from verdict.step_id to step.id.

verdict.step_id is UUID nullable (added in migration 0006 with the comment
"FK deferred until step table exists (Phase 4+)"). All existing rows have
step_id = NULL. The NOT VALID flag skips the full-table scan; existing rows
with NULL satisfy the nullable FK regardless. The constraint is validated in
the next migration using SHARE UPDATE EXCLUSIVE to avoid a prolonged lock.

Revision ID: 0018
Revises: 0017
"""

from alembic import op

revision: str = "0018"
down_revision: str | None = "0017"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.execute("""
        ALTER TABLE verdict
            ADD CONSTRAINT fk_verdict_step
            FOREIGN KEY (step_id) REFERENCES step(id) ON DELETE RESTRICT
            NOT VALID
    """)


def downgrade() -> None:
    op.execute("ALTER TABLE verdict DROP CONSTRAINT fk_verdict_step")
