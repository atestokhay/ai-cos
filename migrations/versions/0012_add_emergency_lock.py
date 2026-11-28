"""Add emergency_lock sentinel table and fn_worker_check_emergency function.

The emergency_lock table is a single-row synchronization primitive for the
emergency-stop / worker-claim protocol. is_active mirrors the current emergency
state so FOR SHARE locking works without granting worker access to governance tables.

The SECURITY DEFINER function fn_worker_check_emergency() acquires FOR SHARE on
the sentinel row using the owner's (migrator's) privileges. The lock is held in
the caller's transaction, serialising the emergency check against governance
activation which uses FOR UPDATE on the same row.

Revision ID: 0012
Revises: 0011
"""

from alembic import op

revision: str = "0012"
down_revision: str | None = "0011"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE emergency_lock (
            id        INTEGER PRIMARY KEY DEFAULT 1
                          CHECK (id = 1),
            is_active BOOLEAN NOT NULL DEFAULT false
        )
    """)
    op.execute("INSERT INTO emergency_lock (id, is_active) VALUES (1, false)")

    # governance needs SELECT (FOR UPDATE) and UPDATE (SET is_active).
    op.execute("GRANT SELECT, UPDATE ON emergency_lock TO governance")

    # Worker does NOT receive any direct grant on emergency_lock.
    # It accesses the row exclusively through fn_worker_check_emergency().

    # SECURITY DEFINER: runs with migrator's privileges (owner).
    # SET search_path: fixed, non-injectable.
    # FOR SHARE: lock held for the duration of the caller's explicit transaction.
    op.execute("""
        CREATE OR REPLACE FUNCTION fn_worker_check_emergency()
            RETURNS BOOLEAN
            LANGUAGE sql
            SECURITY DEFINER
            SET search_path = pg_catalog, public
        AS $$
            SELECT is_active
            FROM public.emergency_lock
            WHERE id = 1
            FOR SHARE;
        $$
    """)
    op.execute("REVOKE EXECUTE ON FUNCTION fn_worker_check_emergency() FROM PUBLIC")
    op.execute("GRANT EXECUTE ON FUNCTION fn_worker_check_emergency() TO worker")


def downgrade() -> None:
    op.execute("REVOKE EXECUTE ON FUNCTION fn_worker_check_emergency() FROM worker")
    op.execute("DROP FUNCTION fn_worker_check_emergency()")
    op.execute("REVOKE SELECT, UPDATE ON emergency_lock FROM governance")
    op.execute("DROP TABLE emergency_lock")
