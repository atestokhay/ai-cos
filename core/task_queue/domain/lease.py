"""Lease ownership and fencing contracts.

job.fencing_generation is the single authoritative stale-write guard.
Every worker-owned mutation must call validate_lease() before proceeding;
a LeaseLostError means the worker must stop immediately.
"""

import uuid
from dataclasses import dataclass
from datetime import datetime

from core.task_queue.domain.entities import Job
from core.task_queue.domain.exceptions import LeaseLostError
from core.task_queue.domain.states import JobState


@dataclass(frozen=True)
class LeaseOwnership:
    """Captured at claim time. Carried by the worker for the duration of the run."""

    job_id: uuid.UUID
    run_id: uuid.UUID
    worker_id: uuid.UUID
    fencing_generation: int
    lease_expiry: datetime


def validate_lease(ownership: LeaseOwnership, job: Job, now: datetime) -> None:
    """Assert the worker still owns the job.

    Checks all five guards in order:
    1. Worker identity
    2. Fencing generation
    3. Job state is LEASED or RUNNING (not recovered/cancelled)
    4. Lease has not expired
    5. Job ID matches

    Raises LeaseLostError if any guard fails. The caller must treat this as
    an unrecoverable signal and stop all work on the associated run immediately.
    """
    if job.id != ownership.job_id:
        raise LeaseLostError(
            f"job id mismatch: expected {ownership.job_id!r}, got {job.id!r}"
        )
    if job.worker_id != ownership.worker_id:
        raise LeaseLostError(
            f"job {ownership.job_id}: worker mismatch "
            f"(expected {ownership.worker_id!r}, got {job.worker_id!r})"
        )
    if job.fencing_generation != ownership.fencing_generation:
        raise LeaseLostError(
            f"job {ownership.job_id}: fencing generation advanced "
            f"(expected {ownership.fencing_generation}, got {job.fencing_generation})"
        )
    if job.state not in (JobState.LEASED, JobState.RUNNING):
        raise LeaseLostError(
            f"job {ownership.job_id}: unexpected state {job.state.value!r}"
        )
    if job.lease_expiry is None or job.lease_expiry <= now:
        raise LeaseLostError(
            f"job {ownership.job_id}: lease has expired (expiry={job.lease_expiry})"
        )
