"""Integration tests for the job queue against the real PostgreSQL container.

Run inside the api container:
    sudo docker compose exec -T api pytest -q -p no:cacheprovider tests/integration/test_task_queue.py

Jobs are enqueued as the `app` role and claimed as the `worker` role. No role
may DELETE queue rows, so each test first cancels whatever earlier tests left
unfinished. The compose `worker` service must not be running (it is behind the
`worker` profile): it would claim the jobs these tests enqueue.
"""

import logging
import os
import threading
import uuid
from collections.abc import Iterator

import pytest
from sqlalchemy import URL, Engine, create_engine, text
from sqlalchemy.exc import DBAPIError

from apps.worker.executor import StubExecutor
from apps.worker.loop import WorkerLoop
from core.contracts.task_queue import EnqueueRequest, JobClaimResult
from core.task_queue.application.claim_job import ClaimJob, ownership_of
from core.task_queue.application.complete_job import CompleteJob
from core.task_queue.application.enqueue_job import EnqueueJob
from core.task_queue.application.execute_step import ExecuteStep
from core.task_queue.application.recover_expired import RecoverExpired
from core.task_queue.application.renew_lease import RenewLease
from core.task_queue.domain.exceptions import EmergencyActiveError, LeaseLostError
from core.task_queue.domain.lease import LeaseOwnership
from core.task_queue.domain.states import JobState
from core.task_queue.domain.steps import StepOutcome
from core.task_queue.infrastructure.sql_task_queue import (
    SqlHeartbeat,
    SqlJobClaimer,
    SqlJobCompletion,
    SqlJobEnqueuer,
    SqlRecovery,
    SqlStepStore,
    SqlWorkerRegistry,
)

LOCK_NOT_AVAILABLE = "55P03"


def _make_engine(username: str, password: str) -> Engine:
    url = URL.create(
        "postgresql+psycopg",
        username=username,
        password=password,
        host=os.environ.get("DB_HOST", "db"),
        port=int(os.environ.get("DB_PORT", "5432")),
        database=os.environ.get("DB_NAME", "aicos"),
    )
    return create_engine(url, pool_size=10, pool_timeout=10, pool_pre_ping=True)


@pytest.fixture(scope="module")
def app_engine() -> Iterator[Engine]:
    engine = _make_engine("app", os.environ["APP_DB_PASSWORD"])
    yield engine
    engine.dispose()


@pytest.fixture(scope="module")
def worker_engine() -> Iterator[Engine]:
    engine = _make_engine("worker", os.environ["WORKER_DB_PASSWORD"])
    yield engine
    engine.dispose()


@pytest.fixture(scope="module")
def governance_engine() -> Iterator[Engine]:
    engine = _make_engine("governance", os.environ["GOVERNANCE_DB_PASSWORD"])
    yield engine
    engine.dispose()


def _set_emergency(governance_engine: Engine, active: bool) -> None:
    with governance_engine.begin() as conn:
        conn.execute(text("SELECT id FROM emergency_lock WHERE id = 1 FOR UPDATE"))
        conn.execute(
            text("UPDATE emergency_lock SET is_active = :active WHERE id = 1"),
            {"active": active},
        )


@pytest.fixture(autouse=True)
def clean_queue(worker_engine: Engine, governance_engine: Engine) -> Iterator[None]:
    """Start from an empty queue and an inactive emergency lock."""
    _set_emergency(governance_engine, False)
    with worker_engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE job SET state = 'cancelled', lease_expiry = NULL "
                "WHERE state IN ('queued', 'leased', 'running')"
            )
        )
    yield
    _set_emergency(governance_engine, False)


# --- helpers ----------------------------------------------------------------


def _enqueue(app_engine: Engine, key: str | None = None, max_attempts: int = 3) -> uuid.UUID:
    task_id = uuid.uuid4()
    with app_engine.begin() as conn:
        conn.execute(
            text("INSERT INTO task (id, department) VALUES (:id, 'engineering')"),
            {"id": str(task_id)},
        )
    request = EnqueueRequest(
        task_id=task_id, type="stub", idempotency_key=key or f"test-{uuid.uuid4()}"
    )
    return EnqueueJob(SqlJobEnqueuer(app_engine), max_attempts).execute(request).job_id


def _worker(worker_engine: Engine) -> uuid.UUID:
    return SqlWorkerRegistry(worker_engine).register("test-host", os.getpid()).id


def _claim(worker_engine: Engine, worker_id: uuid.UUID) -> JobClaimResult | None:
    return ClaimJob(SqlJobClaimer(worker_engine)).execute(worker_id)


def _claim_owned(
    worker_engine: Engine, worker_id: uuid.UUID
) -> tuple[JobClaimResult, LeaseOwnership]:
    claim = _claim(worker_engine, worker_id)
    assert claim is not None
    return claim, ownership_of(claim, worker_id)


def _expire_lease(worker_engine: Engine, job_id: uuid.UUID) -> None:
    with worker_engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE job SET lease_expiry = now() - interval '1 second' WHERE id = :id"
            ),
            {"id": str(job_id)},
        )


def _recover(worker_engine: Engine) -> int:
    return RecoverExpired(SqlRecovery(worker_engine)).execute()


def _job(worker_engine: Engine, job_id: uuid.UUID):
    with worker_engine.connect() as conn:
        return conn.execute(
            text(
                "SELECT state, worker_id, lease_expiry, attempt_count, fencing_generation "
                "FROM job WHERE id = :id"
            ),
            {"id": str(job_id)},
        ).one()


def _run_states(worker_engine: Engine, job_id: uuid.UUID) -> list[str]:
    with worker_engine.connect() as conn:
        return list(
            conn.execute(
                text("SELECT state FROM run WHERE job_id = :id ORDER BY created_at, id"),
                {"id": str(job_id)},
            ).scalars()
        )


def _step_count(worker_engine: Engine, job_id: uuid.UUID) -> int:
    with worker_engine.connect() as conn:
        return conn.execute(
            text(
                "SELECT count(*) FROM step s JOIN run r ON r.id = s.run_id "
                "WHERE r.job_id = :id"
            ),
            {"id": str(job_id)},
        ).scalar_one()


class CountingStep:
    def __init__(self) -> None:
        self.calls = 0

    def __call__(self) -> StepOutcome:
        self.calls += 1
        return StepOutcome(result={"answer": 42}, usage={"tokens": 7})


# --- concurrent claim -------------------------------------------------------


def test_two_workers_cannot_claim_the_same_job(
    app_engine: Engine, worker_engine: Engine
) -> None:
    job_id = _enqueue(app_engine)
    workers = [_worker(worker_engine) for _ in range(8)]
    barrier = threading.Barrier(len(workers))
    results: list[JobClaimResult | None] = []
    errors: list[BaseException] = []
    lock = threading.Lock()

    def attempt(worker_id: uuid.UUID) -> None:
        try:
            barrier.wait(timeout=10)
            claim = _claim(worker_engine, worker_id)
            with lock:
                results.append(claim)
        except BaseException as exc:  # surfaced below
            with lock:
                errors.append(exc)

    threads = [threading.Thread(target=attempt, args=(w,)) for w in workers]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert errors == []
    claimed = [r for r in results if r is not None]
    assert len(results) == len(workers)
    assert [c.job_id for c in claimed] == [job_id]
    job = _job(worker_engine, job_id)
    assert (job.state, job.attempt_count, job.fencing_generation) == ("leased", 1, 1)
    assert _run_states(worker_engine, job_id) == ["leased"]


def test_concurrent_workers_each_get_a_different_job(
    app_engine: Engine, worker_engine: Engine
) -> None:
    job_ids = {_enqueue(app_engine) for _ in range(5)}
    workers = [_worker(worker_engine) for _ in range(5)]
    barrier = threading.Barrier(len(workers))
    claimed: list[uuid.UUID] = []
    lock = threading.Lock()

    def attempt(worker_id: uuid.UUID) -> None:
        barrier.wait(timeout=10)
        claim = _claim(worker_engine, worker_id)
        if claim is not None:
            with lock:
                claimed.append(claim.job_id)

    threads = [threading.Thread(target=attempt, args=(w,)) for w in workers]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert len(claimed) == len(set(claimed))
    assert set(claimed) <= job_ids
    # Whatever a contended round skipped is picked up by the next claim.
    while (claim := _claim(worker_engine, workers[0])) is not None:
        claimed.append(claim.job_id)
    assert sorted(claimed) == sorted(job_ids)


def test_claim_skips_a_locked_row_instead_of_waiting(
    app_engine: Engine, worker_engine: Engine
) -> None:
    job_id = _enqueue(app_engine)
    worker_id = _worker(worker_engine)
    with worker_engine.connect() as holder:
        holder.execute(
            text("SELECT id FROM job WHERE id = :id FOR UPDATE"), {"id": str(job_id)}
        )
        assert _claim(worker_engine, worker_id) is None  # returns at once
        holder.rollback()
    claim = _claim(worker_engine, worker_id)
    assert claim is not None and claim.job_id == job_id


def test_no_row_lock_is_held_after_the_claim_returns(
    app_engine: Engine, worker_engine: Engine
) -> None:
    job_id = _enqueue(app_engine)
    claim, _ = _claim_owned(worker_engine, _worker(worker_engine))
    assert claim.job_id == job_id
    # The claim is committed: another session can lock the row without waiting.
    with worker_engine.connect() as other:
        try:
            other.execute(
                text("SELECT id FROM job WHERE id = :id FOR UPDATE NOWAIT"),
                {"id": str(job_id)},
            )
        except DBAPIError as exc:
            assert exc.orig.sqlstate != LOCK_NOT_AVAILABLE, "claim left a row lock"
            raise
        other.rollback()
    job = _job(worker_engine, job_id)
    assert job.state == "leased"
    assert job.worker_id is not None and job.lease_expiry is not None


# --- heartbeat, lease expiry and reclaim ------------------------------------


def test_heartbeat_extends_the_lease(app_engine: Engine, worker_engine: Engine) -> None:
    _enqueue(app_engine)
    claim, ownership = _claim_owned(worker_engine, _worker(worker_engine))

    renewed = RenewLease(SqlHeartbeat(worker_engine, lease_seconds=600)).execute(ownership)

    assert renewed > claim.lease_expiry
    assert _job(worker_engine, claim.job_id).lease_expiry == renewed


def test_live_lease_is_not_recovered(app_engine: Engine, worker_engine: Engine) -> None:
    job_id = _enqueue(app_engine)
    _claim_owned(worker_engine, _worker(worker_engine))
    assert _recover(worker_engine) == 0
    assert _job(worker_engine, job_id).state == "leased"


def test_expired_lease_is_reclaimed_by_another_worker(
    app_engine: Engine, worker_engine: Engine
) -> None:
    job_id = _enqueue(app_engine)
    first, first_ownership = _claim_owned(worker_engine, _worker(worker_engine))
    CompleteJob(SqlJobCompletion(worker_engine)).mark_running(first_ownership)
    assert _claim(worker_engine, _worker(worker_engine)) is None  # still leased

    _expire_lease(worker_engine, job_id)
    assert _recover(worker_engine) == 1

    job = _job(worker_engine, job_id)
    assert (job.state, job.worker_id, job.lease_expiry) == ("queued", None, None)
    assert _run_states(worker_engine, job_id) == ["lost"]

    second_worker = _worker(worker_engine)
    second = _claim(worker_engine, second_worker)
    assert second is not None and second.job_id == job_id
    assert second.run_id != first.run_id
    assert second.attempt_count == 2
    assert second.fencing_generation > first.fencing_generation
    assert _job(worker_engine, job_id).worker_id == second_worker


def test_heartbeat_after_expiry_reports_the_lease_lost(
    app_engine: Engine, worker_engine: Engine
) -> None:
    job_id = _enqueue(app_engine)
    _, ownership = _claim_owned(worker_engine, _worker(worker_engine))
    _expire_lease(worker_engine, job_id)
    with pytest.raises(LeaseLostError):
        RenewLease(SqlHeartbeat(worker_engine)).execute(ownership)


# --- fencing: zombie worker -------------------------------------------------


def test_zombie_worker_cannot_write_after_another_worker_took_over(
    app_engine: Engine, worker_engine: Engine
) -> None:
    job_id = _enqueue(app_engine)
    _, zombie = _claim_owned(worker_engine, _worker(worker_engine))
    _expire_lease(worker_engine, job_id)
    _recover(worker_engine)
    _, owner = _claim_owned(worker_engine, _worker(worker_engine))
    before = _job(worker_engine, job_id)

    completion = CompleteJob(SqlJobCompletion(worker_engine))
    late_step = CountingStep()
    with pytest.raises(LeaseLostError):
        RenewLease(SqlHeartbeat(worker_engine)).execute(zombie)
    with pytest.raises(LeaseLostError):
        completion.mark_running(zombie)
    with pytest.raises(LeaseLostError):
        ExecuteStep(SqlStepStore(worker_engine)).execute(
            zombie, 0, "tool_call", "zombie-hash", late_step
        )
    with pytest.raises(LeaseLostError):
        completion.succeed(zombie)
    with pytest.raises(LeaseLostError):
        completion.fail(zombie, retryable=True)

    # Nothing the zombie attempted reached the database.
    assert _job(worker_engine, job_id) == before
    assert _step_count(worker_engine, job_id) == 0
    assert _run_states(worker_engine, job_id) == ["lost", "leased"]

    # The current owner is unaffected and finishes normally.
    completion.mark_running(owner)
    completion.succeed(owner)
    assert _job(worker_engine, job_id).state == "succeeded"
    assert _run_states(worker_engine, job_id) == ["lost", "succeeded"]


def test_final_write_is_rejected_once_the_lease_has_expired(
    app_engine: Engine, worker_engine: Engine
) -> None:
    job_id = _enqueue(app_engine)
    _, ownership = _claim_owned(worker_engine, _worker(worker_engine))
    completion = CompleteJob(SqlJobCompletion(worker_engine))
    completion.mark_running(ownership)
    _expire_lease(worker_engine, job_id)  # not yet recovered by anyone

    with pytest.raises(LeaseLostError):
        completion.succeed(ownership)

    assert _job(worker_engine, job_id).state == "running"
    assert _run_states(worker_engine, job_id) == ["running"]


# --- idempotency ------------------------------------------------------------


def test_enqueue_with_the_same_key_returns_the_first_job(
    app_engine: Engine, worker_engine: Engine
) -> None:
    key = f"test-{uuid.uuid4()}"
    task_id = uuid.uuid4()
    with app_engine.begin() as conn:
        conn.execute(
            text("INSERT INTO task (id, department) VALUES (:id, 'engineering')"),
            {"id": str(task_id)},
        )
    enqueue = EnqueueJob(SqlJobEnqueuer(app_engine))
    request = EnqueueRequest(task_id=task_id, type="stub", idempotency_key=key)

    first = enqueue.execute(request)
    second = enqueue.execute(request)

    assert (first.created, second.created) == (True, False)
    assert second.job_id == first.job_id
    with worker_engine.connect() as conn:
        count = conn.execute(
            text("SELECT count(*) FROM job WHERE idempotency_key = :key"), {"key": key}
        ).scalar_one()
    assert count == 1


def test_reclaimed_job_returns_the_stored_step_without_running_it_again(
    app_engine: Engine, worker_engine: Engine
) -> None:
    job_id = _enqueue(app_engine)
    execute_step = ExecuteStep(SqlStepStore(worker_engine))
    completion = CompleteJob(SqlJobCompletion(worker_engine))
    step = CountingStep()

    _, first_owner = _claim_owned(worker_engine, _worker(worker_engine))
    completion.mark_running(first_owner)
    first = execute_step.execute(first_owner, 0, "tool_call", "hash-0", step)
    assert (step.calls, first.reused) == (1, False)

    # The worker dies after committing the step; another worker takes the job.
    _expire_lease(worker_engine, job_id)
    _recover(worker_engine)
    _, second_owner = _claim_owned(worker_engine, _worker(worker_engine))
    completion.mark_running(second_owner)
    second = execute_step.execute(second_owner, 0, "tool_call", "hash-0", step)

    assert step.calls == 1  # not executed again
    assert second.reused is True
    assert (second.run_id, second.step_id) == (first.run_id, first.step_id)
    assert second.result == {"answer": 42}
    assert _step_count(worker_engine, job_id) == 1

    # A step that was never committed is still executed.
    third = execute_step.execute(second_owner, 1, "tool_call", "hash-1", step)
    assert (step.calls, third.reused) == (2, False)
    assert third.run_id == second_owner.run_id


# --- attempt limit ----------------------------------------------------------


def test_job_becomes_dead_after_the_attempt_limit(
    app_engine: Engine, worker_engine: Engine, caplog: pytest.LogCaptureFixture
) -> None:
    job_id = _enqueue(app_engine, max_attempts=3)
    worker_id = _worker(worker_engine)

    with caplog.at_level(logging.ERROR, logger="core.task_queue"):
        for attempt in (1, 2, 3):
            claim = _claim(worker_engine, worker_id)
            assert claim is not None and claim.attempt_count == attempt
            assert "job.dead" not in caplog.text
            _expire_lease(worker_engine, job_id)
            assert _recover(worker_engine) == 1

    job = _job(worker_engine, job_id)
    assert (job.state, job.attempt_count) == ("dead", 3)
    assert _run_states(worker_engine, job_id) == ["lost", "lost", "lost"]
    dead_lines = [r.getMessage() for r in caplog.records if "job.dead" in r.getMessage()]
    assert len(dead_lines) == 1 and str(job_id) in dead_lines[0]
    # A dead job is never handed out again.
    assert _claim(worker_engine, worker_id) is None
    assert _recover(worker_engine) == 0


def test_transient_failure_requeues_and_other_failures_do_not(
    app_engine: Engine, worker_engine: Engine
) -> None:
    completion = CompleteJob(SqlJobCompletion(worker_engine))
    worker_id = _worker(worker_engine)

    retried = _enqueue(app_engine)
    _, ownership = _claim_owned(worker_engine, worker_id)
    completion.mark_running(ownership)
    assert completion.fail(ownership, retryable=True) is JobState.QUEUED
    assert _job(worker_engine, retried).state == "queued"
    assert _run_states(worker_engine, retried) == ["failed"]

    # cancel it so the next claim takes the second job
    with worker_engine.begin() as conn:
        conn.execute(
            text("UPDATE job SET state = 'cancelled' WHERE id = :id"), {"id": str(retried)}
        )
    rejected = _enqueue(app_engine)
    _, ownership = _claim_owned(worker_engine, worker_id)
    completion.mark_running(ownership)
    assert completion.fail(ownership, retryable=False) is JobState.FAILED
    assert _job(worker_engine, rejected).state == "failed"
    assert _claim(worker_engine, worker_id) is None


# --- emergency stop ---------------------------------------------------------


def test_no_job_is_claimed_while_an_emergency_is_active(
    app_engine: Engine, worker_engine: Engine, governance_engine: Engine
) -> None:
    job_id = _enqueue(app_engine)
    worker_id = _worker(worker_engine)
    _set_emergency(governance_engine, True)
    try:
        with pytest.raises(EmergencyActiveError):
            _claim(worker_engine, worker_id)
        assert _job(worker_engine, job_id).state == "queued"
    finally:
        _set_emergency(governance_engine, False)
    assert _claim(worker_engine, worker_id) is not None


# --- worker loop end to end -------------------------------------------------


def test_worker_loop_runs_a_stub_job_to_success(
    app_engine: Engine, worker_engine: Engine
) -> None:
    job_id = _enqueue(app_engine)
    loop = WorkerLoop(
        worker_id=_worker(worker_engine),
        claim_job=ClaimJob(SqlJobClaimer(worker_engine)),
        renew_lease=RenewLease(SqlHeartbeat(worker_engine)),
        execute_step=ExecuteStep(SqlStepStore(worker_engine)),
        complete_job=CompleteJob(SqlJobCompletion(worker_engine)),
        recover_expired=RecoverExpired(SqlRecovery(worker_engine)),
        executor=StubExecutor(steps=2),
        heartbeat_seconds=0.05,
        poll_seconds=0.05,
    )

    assert loop.run_once() is True
    assert loop.run_once() is False

    assert _job(worker_engine, job_id).state == "succeeded"
    assert _run_states(worker_engine, job_id) == ["succeeded"]
    assert _step_count(worker_engine, job_id) == 2
    with worker_engine.connect() as conn:
        steps_used = conn.execute(
            text("SELECT steps_used FROM run WHERE job_id = :id"), {"id": str(job_id)}
        ).scalar_one()
    assert steps_used == 2
