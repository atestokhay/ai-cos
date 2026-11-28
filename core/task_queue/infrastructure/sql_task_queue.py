"""PostgreSQL adapters for the job queue.

Lease times are set and compared with the database clock (`now()`), so workers
on hosts with skewed clocks agree on when a lease expires.

Fencing: every write made on behalf of a claimed job is conditional on the five
guards in `_GUARDS`. A write that matches no row raises LeaseLostError and its
transaction is rolled back, so a worker that lost its lease writes nothing.
"""

import json
import logging
import uuid
from datetime import datetime

from sqlalchemy import Connection, Engine, text

from core.contracts.task_queue import EnqueueRequest, EnqueueResult, JobClaimResult
from core.foundation.ids import new_uuid7
from core.task_queue.domain.entities import Step, Worker
from core.task_queue.domain.exceptions import EmergencyActiveError, LeaseLostError
from core.task_queue.domain.lease import LeaseOwnership
from core.task_queue.domain.policy import (
    LEASE_SECONDS,
    state_after_failure,
    state_after_lease_expiry,
)
from core.task_queue.domain.states import JobState, WorkerState
from core.task_queue.domain.steps import StoredStep

_log = logging.getLogger(__name__)

# The five fencing guards: job id, worker id, fencing generation, state, expiry.
_GUARDS = """
    id = :job_id
    AND worker_id = :worker_id
    AND fencing_generation = :fencing_generation
    AND state IN ('leased', 'running')
    AND lease_expiry > now()
"""


def _guard_params(ownership: LeaseOwnership) -> dict:
    return {
        "job_id": str(ownership.job_id),
        "worker_id": str(ownership.worker_id),
        "fencing_generation": ownership.fencing_generation,
    }


def _lease_lost(ownership: LeaseOwnership) -> LeaseLostError:
    return LeaseLostError(
        f"job {ownership.job_id}: lease no longer held by worker "
        f"{ownership.worker_id} at generation {ownership.fencing_generation}"
    )


def _as_uuid(value: object) -> uuid.UUID:
    return value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))


def _log_dead(job_id: object, attempt_count: int, max_attempts: int, reason: str) -> None:
    # TODO(orchestrator): replace with an Escalation record sent to the manager
    # (architecture §6). That record type is defined by the Orchestrator group.
    _log.error(
        "job.dead job_id=%s attempt_count=%s max_attempts=%s reason=%s",
        job_id,
        attempt_count,
        max_attempts,
        reason,
    )


class SqlJobEnqueuer:
    """Runs as the `app` role (INSERT, SELECT on job)."""

    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    def enqueue(self, request: EnqueueRequest, max_attempts: int) -> EnqueueResult:
        job_id = new_uuid7()
        with self._engine.begin() as conn:
            inserted = conn.execute(
                text(
                    """
                    INSERT INTO job (
                        id, task_id, type, max_attempts, idempotency_key,
                        run_after, off_peak_preference, pinned_agent_version
                    ) VALUES (
                        :id, :task_id, :type, :max_attempts, :idempotency_key,
                        COALESCE(CAST(:run_after AS timestamptz), now()),
                        :off_peak_preference, :pinned_agent_version
                    )
                    ON CONFLICT (idempotency_key) DO NOTHING
                    RETURNING id
                    """
                ),
                {
                    "id": str(job_id),
                    "task_id": str(request.task_id),
                    "type": request.type,
                    "max_attempts": max_attempts,
                    "idempotency_key": request.idempotency_key,
                    "run_after": request.run_after,
                    "off_peak_preference": request.off_peak_preference,
                    "pinned_agent_version": (
                        str(request.pinned_agent_version)
                        if request.pinned_agent_version
                        else None
                    ),
                },
            ).scalar_one_or_none()
            if inserted is not None:
                return EnqueueResult(job_id=job_id, created=True)
            existing = conn.execute(
                text("SELECT id FROM job WHERE idempotency_key = :key"),
                {"key": request.idempotency_key},
            ).scalar_one()
        return EnqueueResult(job_id=_as_uuid(existing), created=False)


class SqlJobReader:
    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    def state_by_idempotency_key(self, idempotency_key: str) -> JobState | None:
        with self._engine.connect() as conn:
            state = conn.execute(
                text("SELECT state FROM job WHERE idempotency_key = :key"),
                {"key": idempotency_key},
            ).scalar_one_or_none()
        return None if state is None else JobState(state)


class SqlJobClaimer:
    """Claims one job in a single short transaction.

    The row lock from FOR UPDATE SKIP LOCKED is released at commit, before the
    caller starts any work; ownership afterwards rests on the lease alone.
    """

    def __init__(self, engine: Engine, lease_seconds: float = LEASE_SECONDS) -> None:
        self._engine = engine
        self._lease_seconds = float(lease_seconds)

    def claim(self, worker_id: uuid.UUID) -> JobClaimResult | None:
        run_id = new_uuid7()
        with self._engine.begin() as conn:
            # Holds FOR SHARE on emergency_lock until commit, serialising this
            # claim against an emergency-stop activation.
            if conn.execute(text("SELECT fn_worker_check_emergency()")).scalar_one():
                raise EmergencyActiveError("emergency stop is active; no new leases")

            row = conn.execute(
                text(
                    """
                    WITH candidate AS (
                        SELECT id FROM job
                        WHERE state = 'queued'
                          AND run_after <= now()
                          AND attempt_count < max_attempts
                        ORDER BY run_after, id
                        FOR UPDATE SKIP LOCKED
                        LIMIT 1
                    )
                    UPDATE job
                    SET state = 'leased',
                        worker_id = :worker_id,
                        lease_expiry = now() + make_interval(secs => :lease_seconds),
                        attempt_count = job.attempt_count + 1,
                        fencing_generation = job.fencing_generation + 1
                    FROM candidate
                    WHERE job.id = candidate.id
                    RETURNING job.id, job.task_id, job.type, job.attempt_count,
                              job.max_attempts, job.fencing_generation, job.lease_expiry,
                              job.pinned_agent_version
                    """
                ),
                {"worker_id": str(worker_id), "lease_seconds": self._lease_seconds},
            ).one_or_none()
            if row is None:
                return None

            conn.execute(
                text(
                    """
                    INSERT INTO run (id, job_id, worker_id, fencing_generation, state, started_at)
                    VALUES (:id, :job_id, :worker_id, :fencing_generation, 'leased', now())
                    """
                ),
                {
                    "id": str(run_id),
                    "job_id": str(row.id),
                    "worker_id": str(worker_id),
                    "fencing_generation": row.fencing_generation,
                },
            )
        return JobClaimResult(
            job_id=_as_uuid(row.id),
            run_id=run_id,
            task_id=_as_uuid(row.task_id),
            job_type=row.type,
            attempt_count=row.attempt_count,
            max_attempts=row.max_attempts,
            fencing_generation=row.fencing_generation,
            lease_expiry=row.lease_expiry,
            pinned_agent_version=(
                None if row.pinned_agent_version is None else _as_uuid(row.pinned_agent_version)
            ),
        )


class SqlHeartbeat:
    def __init__(self, engine: Engine, lease_seconds: float = LEASE_SECONDS) -> None:
        self._engine = engine
        self._lease_seconds = float(lease_seconds)

    def renew(self, ownership: LeaseOwnership) -> datetime:
        with self._engine.begin() as conn:
            expiry = conn.execute(
                text(
                    f"""
                    UPDATE job
                    SET lease_expiry = now() + make_interval(secs => :lease_seconds)
                    WHERE {_GUARDS}
                    RETURNING lease_expiry
                    """
                ),
                {**_guard_params(ownership), "lease_seconds": self._lease_seconds},
            ).scalar_one_or_none()
            if expiry is None:
                raise _lease_lost(ownership)
        return expiry


class SqlStepStore:
    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    def find_prior(
        self, job_id: uuid.UUID, sequence: int, request_hash: str
    ) -> StoredStep | None:
        with self._engine.connect() as conn:
            row = conn.execute(
                text(
                    """
                    SELECT s.id, s.run_id, s.sequence, s.result
                    FROM step s
                    JOIN run r ON r.id = s.run_id
                    WHERE r.job_id = :job_id
                      AND s.sequence = :sequence
                      AND s.request_hash = :request_hash
                    ORDER BY s.created_at, s.id
                    LIMIT 1
                    """
                ),
                {
                    "job_id": str(job_id),
                    "sequence": sequence,
                    "request_hash": request_hash,
                },
            ).one_or_none()
        if row is None:
            return None
        return StoredStep(
            id=_as_uuid(row.id),
            run_id=_as_uuid(row.run_id),
            sequence=row.sequence,
            result=row.result,
        )

    def append(self, ownership: LeaseOwnership, step: Step) -> None:
        with self._engine.begin() as conn:
            _require_lease(conn, ownership)
            conn.execute(
                text(
                    """
                    INSERT INTO step (
                        id, run_id, sequence, kind, request_hash,
                        redacted_result_ref, usage, result
                    ) VALUES (
                        :id, :run_id, :sequence, :kind, :request_hash,
                        :redacted_result_ref,
                        CAST(:usage AS jsonb), CAST(:result AS jsonb)
                    )
                    """
                ),
                {
                    "id": str(step.id),
                    "run_id": str(step.run_id),
                    "sequence": step.sequence,
                    "kind": step.kind,
                    "request_hash": step.request_hash,
                    "redacted_result_ref": step.redacted_result_ref,
                    "usage": json.dumps(step.usage) if step.usage is not None else None,
                    "result": json.dumps(step.result) if step.result is not None else None,
                },
            )
            conn.execute(
                text("UPDATE run SET steps_used = steps_used + 1 WHERE id = :run_id"),
                {"run_id": str(step.run_id)},
            )


def _require_lease(conn: Connection, ownership: LeaseOwnership) -> None:
    """Lock the job row if the lease still holds; otherwise raise LeaseLostError.

    The row lock lasts until the caller's transaction ends, so recovery cannot
    take the job back between this check and the caller's write.
    """
    held = conn.execute(
        text(f"SELECT 1 FROM job WHERE {_GUARDS} FOR UPDATE"),
        _guard_params(ownership),
    ).one_or_none()
    if held is None:
        raise _lease_lost(ownership)


class SqlJobCompletion:
    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    def mark_running(self, ownership: LeaseOwnership) -> None:
        with self._engine.begin() as conn:
            updated = conn.execute(
                text(f"UPDATE job SET state = 'running' WHERE {_GUARDS}"),
                _guard_params(ownership),
            )
            if updated.rowcount == 0:
                raise _lease_lost(ownership)
            conn.execute(
                text("UPDATE run SET state = 'running' WHERE id = :run_id AND state = 'leased'"),
                {"run_id": str(ownership.run_id)},
            )

    def succeed(self, ownership: LeaseOwnership) -> None:
        with self._engine.begin() as conn:
            updated = conn.execute(
                text(
                    f"UPDATE job SET state = 'succeeded', lease_expiry = NULL WHERE {_GUARDS}"
                ),
                _guard_params(ownership),
            )
            if updated.rowcount == 0:
                raise _lease_lost(ownership)
            _end_run(conn, ownership.run_id, "succeeded")

    def fail(self, ownership: LeaseOwnership, retryable: bool) -> JobState:
        with self._engine.begin() as conn:
            row = conn.execute(
                text(
                    f"SELECT attempt_count, max_attempts FROM job WHERE {_GUARDS} FOR UPDATE"
                ),
                _guard_params(ownership),
            ).one_or_none()
            if row is None:
                raise _lease_lost(ownership)
            next_state = state_after_failure(row.attempt_count, row.max_attempts, retryable)
            _release_job(conn, ownership.job_id, next_state)
            _end_run(conn, ownership.run_id, "failed")
        if next_state is JobState.DEAD:
            _log_dead(ownership.job_id, row.attempt_count, row.max_attempts, "run_failed")
        return next_state


def _end_run(conn: Connection, run_id: object, state: str) -> None:
    conn.execute(
        text(
            "UPDATE run SET state = :state, ended_at = now() "
            "WHERE id = :run_id AND state IN ('leased', 'running')"
        ),
        {"run_id": str(run_id), "state": state},
    )


def _release_job(conn: Connection, job_id: object, next_state: JobState) -> None:
    """Take the job away from its worker. Advancing fencing_generation makes every
    write by the previous holder fail its guards."""
    # TODO: exponential backoff with jitter on re-queue (architecture §6). The
    # parameters are not specified yet, so a re-queued job is claimable at once.
    conn.execute(
        text(
            """
            UPDATE job
            SET state = :state,
                worker_id = NULL,
                lease_expiry = NULL,
                fencing_generation = fencing_generation + 1
            WHERE id = :job_id
            """
        ),
        {"job_id": str(job_id), "state": next_state.value},
    )


class SqlRecovery:
    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    def recover_expired(self, now: datetime | None = None) -> int:
        dead: list[tuple[object, int, int]] = []
        with self._engine.begin() as conn:
            expired = conn.execute(
                text(
                    """
                    SELECT id, attempt_count, max_attempts FROM job
                    WHERE state IN ('leased', 'running')
                      AND lease_expiry <= COALESCE(CAST(:now AS timestamptz), now())
                    ORDER BY lease_expiry
                    FOR UPDATE SKIP LOCKED
                    """
                ),
                {"now": now},
            ).all()
            for row in expired:
                conn.execute(
                    text(
                        "UPDATE run SET state = 'lost', ended_at = now() "
                        "WHERE job_id = :job_id AND state IN ('leased', 'running')"
                    ),
                    {"job_id": str(row.id)},
                )
                next_state = state_after_lease_expiry(row.attempt_count, row.max_attempts)
                _release_job(conn, row.id, next_state)
                if next_state is JobState.DEAD:
                    dead.append((row.id, row.attempt_count, row.max_attempts))
        for job_id, attempt_count, max_attempts in dead:
            _log_dead(job_id, attempt_count, max_attempts, "lease_expired")
        return len(expired)


class SqlWorkerRegistry:
    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    def register(self, hostname: str, pid: int) -> Worker:
        worker_id = new_uuid7()
        with self._engine.begin() as conn:
            row = conn.execute(
                text(
                    """
                    INSERT INTO worker (id, hostname, pid)
                    VALUES (:id, :hostname, :pid)
                    RETURNING state, registered_at, last_heartbeat
                    """
                ),
                {"id": str(worker_id), "hostname": hostname, "pid": pid},
            ).one()
        return Worker(
            id=worker_id,
            hostname=hostname,
            pid=pid,
            state=WorkerState(row.state),
            registered_at=row.registered_at,
            last_heartbeat=row.last_heartbeat,
        )

    def update_heartbeat(self, worker_id: uuid.UUID) -> None:
        with self._engine.begin() as conn:
            conn.execute(
                text("UPDATE worker SET last_heartbeat = now() WHERE id = :id"),
                {"id": str(worker_id)},
            )

    def mark_dead(self, worker_id: uuid.UUID) -> None:
        with self._engine.begin() as conn:
            conn.execute(
                text("UPDATE worker SET state = 'dead' WHERE id = :id"),
                {"id": str(worker_id)},
            )
