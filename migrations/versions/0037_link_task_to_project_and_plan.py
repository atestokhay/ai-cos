"""Link task to project, plan and requirement.

task.project_id and task_requirement.requirement_id were plain UUIDs because
their target tables did not exist (migrations 0013, 0014). Rows written before
this migration cannot reference a real project or requirement, so they are
cleared first. task.title is a short label for display; acceptance_criteria
stays the contract. task.kind separates department work from the
Orchestrator's analysis and question tasks; task.dispatch_seq versions the
job key when a blocked task is released.

app creates tasks with their requirement links.

Revision ID: 0037
Revises: 0036
"""

from alembic import op

revision: str = "0037"
down_revision: str | None = "0036"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.execute("UPDATE task SET project_id = NULL WHERE project_id IS NOT NULL")
    op.execute("DELETE FROM task_requirement")
    op.execute("""
        ALTER TABLE task
            ADD CONSTRAINT fk_task_project
            FOREIGN KEY (project_id) REFERENCES project(id) ON DELETE RESTRICT
    """)
    op.execute("ALTER TABLE task ADD COLUMN plan_id UUID REFERENCES plan(id) ON DELETE RESTRICT")
    op.execute("ALTER TABLE task ADD COLUMN title TEXT NOT NULL DEFAULT ''")
    # kind: 'work' is department work; 'analysis' is the Orchestrator's own
    # specification analysis; 'question' is a one-off founder question.
    op.execute(
        "ALTER TABLE task ADD COLUMN kind TEXT NOT NULL DEFAULT 'work' "
        "CHECK (kind IN ('work','analysis','question'))"
    )
    # Bumped when a blocked task is released back to ready, so its next job
    # gets a new idempotency key instead of the finished one.
    op.execute(
        "ALTER TABLE task ADD COLUMN dispatch_seq INTEGER NOT NULL DEFAULT 0 "
        "CHECK (dispatch_seq >= 0)"
    )
    op.execute("""
        ALTER TABLE task_requirement
            ADD CONSTRAINT fk_task_requirement_requirement
            FOREIGN KEY (requirement_id) REFERENCES requirement(id) ON DELETE RESTRICT
    """)
    op.execute("GRANT INSERT, SELECT ON task_requirement TO app")


def downgrade() -> None:
    op.execute("REVOKE INSERT, SELECT ON task_requirement FROM app")
    op.execute("ALTER TABLE task_requirement DROP CONSTRAINT fk_task_requirement_requirement")
    op.execute("ALTER TABLE task DROP COLUMN dispatch_seq")
    op.execute("ALTER TABLE task DROP COLUMN kind")
    op.execute("ALTER TABLE task DROP COLUMN title")
    op.execute("ALTER TABLE task DROP COLUMN plan_id")
    op.execute("ALTER TABLE task DROP CONSTRAINT fk_task_project")
