import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel


class EnqueueRequest(BaseModel):
    """A job to place on the queue. idempotency_key is unique across jobs."""

    task_id: uuid.UUID
    type: str
    idempotency_key: str
    run_after: datetime | None = None
    off_peak_preference: bool = False
    pinned_agent_version: uuid.UUID | None = None


class EnqueueResult(BaseModel):
    """created is False when a job with the same idempotency key already existed."""

    job_id: uuid.UUID
    created: bool


class JobClaimResult(BaseModel):
    """Returned to the worker after a successful atomic job claim."""

    job_id: uuid.UUID
    run_id: uuid.UUID
    task_id: uuid.UUID
    job_type: str
    attempt_count: int
    max_attempts: int
    fencing_generation: int
    lease_expiry: datetime
    # AgentVersion pinned when the job was created; None for jobs without an agent.
    pinned_agent_version: uuid.UUID | None = None


class StepResult(BaseModel):
    """Result of one step. reused is True when it came from an earlier run."""

    run_id: uuid.UUID
    step_id: uuid.UUID
    sequence: int
    result: dict[str, Any] | None = None
    reused: bool = False
