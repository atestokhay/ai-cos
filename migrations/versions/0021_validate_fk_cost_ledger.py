"""Validate FKs from cost_ledger to run and step.

VALIDATE CONSTRAINT uses SHARE UPDATE EXCLUSIVE — does not block concurrent
reads or writes. Separated from the NOT VALID addition in 0020 so each scan
runs as an independent transaction with minimal lock duration.

Revision ID: 0021
Revises: 0020
"""

from alembic import op

revision: str = "0021"
down_revision: str | None = "0020"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.execute("ALTER TABLE cost_ledger VALIDATE CONSTRAINT fk_cost_ledger_run")
    op.execute("ALTER TABLE cost_ledger VALIDATE CONSTRAINT fk_cost_ledger_step")


def downgrade() -> None:
    # Reverting to NOT VALID state is equivalent to dropping; simply pass here
    # — 0020 downgrade removes the constraints entirely if needed.
    pass
