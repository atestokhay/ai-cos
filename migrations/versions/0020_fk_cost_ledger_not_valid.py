"""Add NOT VALID FKs from cost_ledger to run and step.

cost_ledger.run_id and cost_ledger.step_id are UUID nullable (added in migration
0003). All existing rows have NULL for both columns. NOT VALID skips the
full-table scan; NULLs satisfy nullable FKs. Validation follows in 0021.

Revision ID: 0020
Revises: 0019
"""

from alembic import op

revision: str = "0020"
down_revision: str | None = "0019"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.execute("""
        ALTER TABLE cost_ledger
            ADD CONSTRAINT fk_cost_ledger_run
            FOREIGN KEY (run_id) REFERENCES run(id) ON DELETE RESTRICT
            NOT VALID
    """)
    op.execute("""
        ALTER TABLE cost_ledger
            ADD CONSTRAINT fk_cost_ledger_step
            FOREIGN KEY (step_id) REFERENCES step(id) ON DELETE RESTRICT
            NOT VALID
    """)


def downgrade() -> None:
    op.execute("ALTER TABLE cost_ledger DROP CONSTRAINT fk_cost_ledger_step")
    op.execute("ALTER TABLE cost_ledger DROP CONSTRAINT fk_cost_ledger_run")
