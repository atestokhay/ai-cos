"""Abstract ports for the task_queue application layer.

Infrastructure adapters implement these Protocols. No framework imports
are permitted here; all types come from the domain or core.contracts.
"""

import uuid
from datetime import datetime
from typing import Protocol

from core.contracts.task_queue import EnqueueRequest, EnqueueResult, JobClaimResult
from core.task_queue.domain.entities import Step, Worker
from core.task_queue.domain.lease import LeaseOwnership
from core.task_queue.domain.states import JobState
from core.task_queue.domain.steps import StoredStep


class EmergencyCheckPort(Protocol):
    """Check whether an active emergency stop is in effect.

    The implementation acquires a FOR SHARE lock on emergency_lock via
    fn_worker_check_emergency() inside the caller's transaction.
    """

    def is_active(self) -> bool: ...


class JobEnqueuePort(Protocol):
    """Insert a job, or return the existing one with the same idempotency key."""

    def enqueue(self, request: EnqueueRequest, max_attempts: int) -> EnqueueResult: ...


class JobStatusPort(Protocol):
    """Read a job's state by its idempotency key. None if no such job exists."""

    def state_by_idempotency_key(self, idempotency_key: str) -> JobState | None: ...


class JobClaimPort(Protocol):
    """Atomically claim one claimable job and create its Run row.

    Returns None when no claimable job is available (normal; caller sleeps
    and retries). Raises EmergencyActiveError if emergency_lock.is_active.
    The claim, emergency check, and Run INSERT are one atomic transaction.
    """

    def claim(self, worker_id: uuid.UUID) -> JobClaimResult | None: ...


class HeartbeatPort(Protocol):
    """Renew the lease for a held job.

    Uses all five fencing guards (job id, worker id, fencing generation,
    state, lease expiry). Raises LeaseLostError if the update affects 0 rows.
    Returns the new lease_expiry on success.
    """

    def renew(self, ownership: LeaseOwnership) -> datetime: ...


class StepStorePort(Protocol):
    """Append-only step storage."""

    def find_prior(
        self, job_id: uuid.UUID, sequence: int, request_hash: str
    ) -> StoredStep | None:
        """Return a committed step of any run of this job with the same
        sequence and request hash, or None."""
        ...

    def append(self, ownership: LeaseOwnership, step: Step) -> None:
        """Insert the step if the lease is still valid; else raise LeaseLostError."""
        ...


class JobCompletionPort(Protocol):
    """Fenced state changes made by the worker that holds the lease.

    Every method raises LeaseLostError and writes nothing when the fencing
    guards no longer match.
    """

    def mark_running(self, ownership: LeaseOwnership) -> None: ...
    def succeed(self, ownership: LeaseOwnership) -> None: ...
    def fail(self, ownership: LeaseOwnership, retryable: bool) -> JobState:
        """Record a failed run and return the job's resulting state."""
        ...


class WorkerRegistrationPort(Protocol):
    """Register a worker process and manage its lifecycle state."""

    def register(self, hostname: str, pid: int) -> Worker: ...
    def update_heartbeat(self, worker_id: uuid.UUID) -> None: ...
    def mark_dead(self, worker_id: uuid.UUID) -> None: ...


class RecoveryPort(Protocol):
    """Scan for jobs with an expired lease and re-queue them or mark them dead.

    Increments fencing_generation to invalidate stale workers. Returns the
    number of jobs recovered (re-queued + marked dead). now=None uses the
    database clock, which is also the clock that sets lease_expiry.
    """

    def recover_expired(self, now: datetime | None = None) -> int: ...
