"""SQLAlchemy Core table definitions for the task_queue module.

These objects are used only by infrastructure adapters — never imported into
domain or application layers (enforced by import-linter contracts).
"""

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Column,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    Numeric,
    Table,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB, TIMESTAMPTZ, UUID

metadata = MetaData()

emergency_lock = Table(
    "emergency_lock",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("is_active", Boolean, nullable=False),
    CheckConstraint("id = 1", name="ck_emergency_lock_singleton"),
)

task = Table(
    "task",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True),
    Column("project_id", UUID(as_uuid=True)),  # no FK — Project table deferred
    Column("department", Text, nullable=False),
    Column("state", Text, nullable=False),
    Column("acceptance_criteria", Text, nullable=False),
    Column("deadline", TIMESTAMPTZ),
    Column("budget_envelope", Numeric(18, 8)),
    Column("revision_round", Integer, nullable=False),
    Column("owner_agent_id", UUID(as_uuid=True)),  # FK to agent.id
    Column("parent_task_id", UUID(as_uuid=True), ForeignKey("task.id", ondelete="RESTRICT")),
    Column("created_at", TIMESTAMPTZ, nullable=False),
    CheckConstraint(
        "state IN ('proposed','ready','running','in_review','accepted',"
        "'blocked','revision','failed','cancelled')",
        name="ck_task_state",
    ),
    Index("idx_task_state", "state"),
    Index("idx_task_project", "project_id"),
)

task_requirement = Table(
    "task_requirement",
    metadata,
    Column(
        "task_id",
        UUID(as_uuid=True),
        ForeignKey("task.id", ondelete="CASCADE"),
        nullable=False,
    ),
    Column("requirement_id", UUID(as_uuid=True), nullable=False),  # no FK — deferred
)

worker = Table(
    "worker",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True),
    Column("hostname", Text, nullable=False),
    Column("pid", Integer, nullable=False),
    Column("state", Text, nullable=False),
    Column("registered_at", TIMESTAMPTZ, nullable=False),
    Column("last_heartbeat", TIMESTAMPTZ, nullable=False),
    CheckConstraint(
        "state IN ('idle','busy','draining','dead')",
        name="ck_worker_state",
    ),
)

job = Table(
    "job",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True),
    Column(
        "task_id",
        UUID(as_uuid=True),
        ForeignKey("task.id", ondelete="RESTRICT"),
        nullable=False,
    ),
    Column("type", Text, nullable=False),
    Column("state", Text, nullable=False),
    Column("attempt_count", Integer, nullable=False),
    Column("max_attempts", Integer, nullable=False),
    Column("idempotency_key", Text, nullable=False),
    Column("run_after", TIMESTAMPTZ, nullable=False),
    Column("off_peak_preference", Boolean, nullable=False),
    Column("pinned_agent_version", UUID(as_uuid=True)),  # FK to agent_version.id
    Column("fencing_generation", Integer, nullable=False),
    Column("lease_expiry", TIMESTAMPTZ),
    Column("worker_id", UUID(as_uuid=True), ForeignKey("worker.id", ondelete="SET NULL")),
    Column("created_at", TIMESTAMPTZ, nullable=False),
    CheckConstraint(
        "state IN ('queued','leased','running','succeeded','failed','dead','cancelled')",
        name="ck_job_state",
    ),
    UniqueConstraint("idempotency_key", name="uq_job_idempotency_key"),
    Index("idx_job_claimable", "run_after", postgresql_where="state = 'queued'"),
    Index(
        "idx_job_recovery",
        "lease_expiry",
        postgresql_where="state IN ('leased','running')",
    ),
)

run = Table(
    "run",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True),
    Column(
        "job_id",
        UUID(as_uuid=True),
        ForeignKey("job.id", ondelete="RESTRICT"),
        nullable=False,
    ),
    Column("worker_id", UUID(as_uuid=True), ForeignKey("worker.id", ondelete="SET NULL")),
    Column("fencing_generation", Integer, nullable=False),
    Column("state", Text, nullable=False),
    Column("started_at", TIMESTAMPTZ),
    Column("ended_at", TIMESTAMPTZ),
    Column("steps_used", Integer, nullable=False),
    Column("tokens", Integer, nullable=False),
    Column("cost", Numeric(18, 8)),
    Column("created_at", TIMESTAMPTZ, nullable=False),
    CheckConstraint(
        "state IN ('queued','leased','running','succeeded','failed',"
        "'timed_out','cancelled','lost')",
        name="ck_run_state",
    ),
    Index("idx_run_job_id", "job_id"),
)

step = Table(
    "step",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True),
    Column(
        "run_id",
        UUID(as_uuid=True),
        ForeignKey("run.id", ondelete="RESTRICT"),
        nullable=False,
    ),
    Column("sequence", Integer, nullable=False),
    Column("kind", Text, nullable=False),
    Column("request_hash", Text, nullable=False),
    Column("redacted_result_ref", Text),
    Column("usage", JSONB),
    Column("result", JSONB),
    Column("created_at", TIMESTAMPTZ, nullable=False),
    CheckConstraint("kind IN ('model_call','tool_call')", name="ck_step_kind"),
    UniqueConstraint("run_id", "sequence", name="uq_step_run_sequence"),
)
