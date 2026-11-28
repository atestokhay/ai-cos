"""Validate FK from verdict.step_id to step.id.

VALIDATE CONSTRAINT uses SHARE UPDATE EXCLUSIVE — does not block concurrent
reads or writes. Separated from the NOT VALID addition in 0018 so the scan
runs as an independent transaction with minimal lock duration.

Revision ID: 0019
Revises: 0018
"""

from alembic import op

revision: str = "0019"
down_revision: str | None = "0018"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.execute("ALTER TABLE verdict VALIDATE CONSTRAINT fk_verdict_step")


def downgrade() -> None:
    # Reverting to NOT VALID state is equivalent to dropping and re-adding;
    # simply drop here — 0018 downgrade will remove it entirely if needed.
    pass
