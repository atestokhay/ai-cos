"""Grants for the V1 runtime paths.

- worker: INSERT on task, task_requirement and task_dependency. The
  Orchestrator runs in the worker and creates the analysis and question tasks
  of a command and, after the founder's approval is consumed, the tasks of an
  approved plan. Task state is still changed only through the state machine.
- record kind 'note': a founder's note on a task (api-spec §3.4).
- worker: UPDATE (paused) on department, for the founder's pause command.
- app: SELECT on step (redacted step trace on the task screen: kind, sequence,
  usage; never the result) and on worker (system status).

Revision ID: 0042
Revises: 0041
"""

from alembic import op

revision: str = "0042"
down_revision: str | None = "0041"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.execute("ALTER TABLE record DROP CONSTRAINT record_kind_check")
    op.execute(
        "ALTER TABLE record ADD CONSTRAINT record_kind_check CHECK (kind IN ("
        "'task_assignment','report','blocked','review_request','review_result',"
        "'escalation','proposal','note'))"
    )
    op.execute("GRANT UPDATE (paused) ON department TO worker")
    op.execute("GRANT INSERT ON task TO worker")
    op.execute("GRANT INSERT ON task_requirement TO worker")
    op.execute("GRANT INSERT ON task_dependency TO worker")
    op.execute("GRANT SELECT (id, run_id, sequence, kind, usage, created_at) ON step TO app")
    op.execute("GRANT SELECT ON worker TO app")


def downgrade() -> None:
    op.execute("REVOKE UPDATE (paused) ON department FROM worker")
    op.execute("DELETE FROM record WHERE kind = 'note'")
    op.execute("ALTER TABLE record DROP CONSTRAINT record_kind_check")
    op.execute(
        "ALTER TABLE record ADD CONSTRAINT record_kind_check CHECK (kind IN ("
        "'task_assignment','report','blocked','review_request','review_result',"
        "'escalation','proposal'))"
    )
    op.execute("REVOKE SELECT ON worker FROM app")
    op.execute("REVOKE SELECT (id, run_id, sequence, kind, usage, created_at) ON step FROM app")
    op.execute("REVOKE INSERT ON task_dependency FROM worker")
    op.execute("REVOKE INSERT ON task_requirement FROM worker")
    op.execute("REVOKE INSERT ON task FROM worker")
