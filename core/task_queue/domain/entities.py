import uuid
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from core.task_queue.domain.states import JobState, RunState, TaskState, WorkerState


@dataclass(frozen=True)
class Task:
    id: uuid.UUID
    department: str
    state: TaskState
    acceptance_criteria: str
    project_id: uuid.UUID | None = None
    # FK to task.id — nullable; supports subtask nesting up to depth 3.
    parent_task_id: uuid.UUID | None = None
    deadline: datetime | None = None
    budget_envelope: Decimal | None = None


@dataclass(frozen=True)
class TaskRequirement:
    """One row in the task_requirement many-to-many join table.

    requirement_id references a future requirement table; the FK constraint
    is deferred until that schema exists (see migration 0014).
    """

    task_id: uuid.UUID
    requirement_id: uuid.UUID


@dataclass(frozen=True)
class Worker:
    id: uuid.UUID
    hostname: str
    pid: int
    state: WorkerState
    registered_at: datetime
    last_heartbeat: datetime


@dataclass(frozen=True)
class Job:
    id: uuid.UUID
    task_id: uuid.UUID
    type: str
    state: JobState
    # attempt_count is incremented atomically on claim, not on failure.
    attempt_count: int
    max_attempts: int
    idempotency_key: str
    run_after: datetime
    # Authoritative stale-write guard. Incremented on every claim and every recovery.
    fencing_generation: int
    off_peak_preference: bool = False
    # AgentVersion id; no FK until the Agent schema exists.
    pinned_agent_version: uuid.UUID | None = None
    lease_expiry: datetime | None = None
    worker_id: uuid.UUID | None = None

    def __post_init__(self) -> None:
        if self.max_attempts < 1:
            raise ValueError(f"max_attempts must be >= 1, got {self.max_attempts}")
        if self.attempt_count < 0:
            raise ValueError(f"attempt_count must be >= 0, got {self.attempt_count}")
        if self.fencing_generation < 0:
            raise ValueError(
                f"fencing_generation must be >= 0, got {self.fencing_generation}"
            )


@dataclass(frozen=True)
class Run:
    id: uuid.UUID
    job_id: uuid.UUID
    # Copied from job.fencing_generation at claim time; immutable thereafter.
    fencing_generation: int
    state: RunState
    steps_used: int
    tokens: int
    worker_id: uuid.UUID | None = None
    started_at: datetime | None = None
    ended_at: datetime | None = None
    cost: Decimal | None = None

    def __post_init__(self) -> None:
        if self.fencing_generation < 0:
            raise ValueError(
                f"fencing_generation must be >= 0, got {self.fencing_generation}"
            )
        if self.steps_used < 0:
            raise ValueError(f"steps_used must be >= 0, got {self.steps_used}")
        if self.tokens < 0:
            raise ValueError(f"tokens must be >= 0, got {self.tokens}")


@dataclass(frozen=True)
class Step:
    """Append-only. Never updated after creation."""

    id: uuid.UUID
    run_id: uuid.UUID
    sequence: int
    kind: str  # "model_call" | "tool_call"
    request_hash: str
    redacted_result_ref: str | None = None
    usage: dict | None = None
    # Stored so a re-claimed job returns it instead of executing the step again.
    result: dict | None = None

    def __post_init__(self) -> None:
        if self.sequence < 0:
            raise ValueError(f"sequence must be >= 0, got {self.sequence}")
        if self.kind not in ("model_call", "tool_call"):
            raise ValueError(f"kind must be 'model_call' or 'tool_call', got {self.kind!r}")
