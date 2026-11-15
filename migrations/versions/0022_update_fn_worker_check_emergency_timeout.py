"""Add lock_timeout to fn_worker_check_emergency to prevent indefinite hangs.

The original SQL-language function acquires FOR SHARE on emergency_lock with no
timeout. If a governance activation transaction holds FOR UPDATE and is left idle
(e.g. from a crashed process), every worker claim would block forever.

This migration rewrites the function in PL/pgSQL so that SET LOCAL can be used
to apply a 5-second lock_timeout before the FOR SHARE acquisition. After 5s the
function raises lock_not_available (55P03), which the claim protocol treats as a
retriable transient error. In normal operation, governance activation/deactivation
commits in milliseconds, so 5s is a generous bound.

Revision ID: 0022
Revises: 0021
"""

from alembic import op

revision: str = "0022"
down_revision: str | None = "0021"
branch_labels: str | None = None
depends_on: str | None = None

_CREATE = """
CREATE OR REPLACE FUNCTION fn_worker_check_emergency()
    RETURNS BOOLEAN
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = pg_catalog, public
AS $$
DECLARE
    _is_active BOOLEAN;
BEGIN
    SET LOCAL lock_timeout = '5s';
    SELECT is_active
    INTO _is_active
    FROM public.emergency_lock
    WHERE id = 1
    FOR SHARE;
    RETURN _is_active;
END;
$$
"""

_RESTORE = """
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
"""


def upgrade() -> None:
    op.execute(_CREATE)


def downgrade() -> None:
    op.execute(_RESTORE)
