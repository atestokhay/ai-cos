"""Give the governance role the write paths the gateway now uses.

- approval.payload / tool / requested_by: the approval inbox must show what is
  being approved; until now only the payload hash was stored.
- emergency_state: INSERT and UPDATE. SqlEmergencyStateStore.activate() and
  deactivate() already write this table but the role only had SELECT.
- budget: INSERT and UPDATE, one cap per (scope, scope_id). Caps are set by the
  founder through the gateway after a passkey step-up (data-model §5: written
  and changed only by the Gateway).

The app and worker roles still have no access to any governance table.

Revision ID: 0033
Revises: 0032
"""

from alembic import op

revision: str = "0033"
down_revision: str | None = "0032"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.execute("ALTER TABLE approval ADD COLUMN payload JSONB")
    op.execute("ALTER TABLE approval ADD COLUMN tool TEXT")
    op.execute("ALTER TABLE approval ADD COLUMN requested_by TEXT")
    op.execute("GRANT INSERT, UPDATE ON emergency_state TO governance")
    op.execute("CREATE UNIQUE INDEX uq_budget_scope ON budget (scope, scope_id)")
    op.execute("GRANT INSERT, UPDATE ON budget TO governance")


def downgrade() -> None:
    op.execute("REVOKE INSERT, UPDATE ON budget FROM governance")
    op.execute("DROP INDEX uq_budget_scope")
    op.execute("REVOKE INSERT, UPDATE ON emergency_state FROM governance")
    op.execute("ALTER TABLE approval DROP COLUMN requested_by")
    op.execute("ALTER TABLE approval DROP COLUMN tool")
    op.execute("ALTER TABLE approval DROP COLUMN payload")
