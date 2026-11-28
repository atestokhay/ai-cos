"""Application-layer behaviour of the task queue, against in-memory ports."""

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from core.contracts.task_queue import EnqueueRequest, EnqueueResult
from core.task_queue.application.enqueue_job import EnqueueJob
from core.task_queue.application.execute_step import ExecuteStep
from core.task_queue.domain.entities import Step
from core.task_queue.domain.exceptions import LeaseLostError
from core.task_queue.domain.lease import LeaseOwnership
from core.task_queue.domain.policy import (
    HEARTBEAT_SECONDS,
    LEASE_SECONDS,
    MAX_ATTEMPTS,
    state_after_failure,
    state_after_lease_expiry,
)
from core.task_queue.domain.states import JobState
from core.task_queue.domain.steps import StepOutcome, StoredStep

_NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)


def _ownership(job_id: uuid.UUID | None = None) -> LeaseOwnership:
    return LeaseOwnership(
        job_id=job_id or uuid.uuid4(),
        run_id=uuid.uuid4(),
        worker_id=uuid.uuid4(),
        fencing_generation=1,
        lease_expiry=_NOW + timedelta(seconds=60),
    )


class FakeStepStore:
    """Keeps steps per job; `lease_valid` simulates the fencing guards."""

    def __init__(self) -> None:
        self.steps: list[tuple[uuid.UUID, Step]] = []
        self.lease_valid = True

    def find_prior(self, job_id, sequence, request_hash):
        for owner_job, step in self.steps:
            if (owner_job, step.sequence, step.request_hash) == (
                job_id,
                sequence,
                request_hash,
            ):
                return StoredStep(
                    id=step.id, run_id=step.run_id, sequence=sequence, result=step.result
                )
        return None

    def append(self, ownership, step):
        if not self.lease_valid:
            raise LeaseLostError("lease lost")
        self.steps.append((ownership.job_id, step))


class Counter:
    def __init__(self, result: dict) -> None:
        self.calls = 0
        self._result = result

    def __call__(self) -> StepOutcome:
        self.calls += 1
        return StepOutcome(result=self._result, usage={"tokens": 1})


class TestInitialValues:
    def test_match_architecture_section_6_1(self):
        assert (LEASE_SECONDS, HEARTBEAT_SECONDS, MAX_ATTEMPTS) == (60, 15, 3)


class TestRetryPolicy:
    def test_lost_worker_is_requeued_while_attempts_remain(self):
        assert state_after_lease_expiry(1, 3) is JobState.QUEUED
        assert state_after_lease_expiry(2, 3) is JobState.QUEUED

    def test_lost_worker_at_attempt_limit_is_dead(self):
        assert state_after_lease_expiry(3, 3) is JobState.DEAD

    def test_transient_failure_follows_the_attempt_limit(self):
        assert state_after_failure(1, 3, retryable=True) is JobState.QUEUED
        assert state_after_failure(3, 3, retryable=True) is JobState.DEAD

    def test_non_retryable_failure_is_never_retried(self):
        assert state_after_failure(1, 3, retryable=False) is JobState.FAILED


class TestExecuteStep:
    def test_first_execution_runs_and_stores_the_result(self):
        store = FakeStepStore()
        run = Counter({"value": 42})
        ownership = _ownership()

        result = ExecuteStep(store).execute(ownership, 0, "tool_call", "hash-0", run)

        assert run.calls == 1
        assert result.reused is False
        assert result.result == {"value": 42}
        assert result.run_id == ownership.run_id
        assert [s.id for _, s in store.steps] == [result.step_id]

    def test_reclaimed_job_returns_the_stored_step_without_running_again(self):
        store = FakeStepStore()
        run = Counter({"value": 42})
        job_id = uuid.uuid4()
        first = ExecuteStep(store).execute(
            _ownership(job_id), 0, "tool_call", "hash-0", run
        )

        # same job, new run (re-claimed after a lost lease)
        second = ExecuteStep(store).execute(
            _ownership(job_id), 0, "tool_call", "hash-0", run
        )

        assert run.calls == 1
        assert second.reused is True
        assert (second.run_id, second.step_id) == (first.run_id, first.step_id)
        assert second.result == {"value": 42}
        assert len(store.steps) == 1

    def test_different_request_hash_is_executed(self):
        store = FakeStepStore()
        run = Counter({})
        job_id = uuid.uuid4()
        ExecuteStep(store).execute(_ownership(job_id), 0, "tool_call", "hash-a", run)
        ExecuteStep(store).execute(_ownership(job_id), 0, "tool_call", "hash-b", run)
        assert run.calls == 2

    def test_another_jobs_step_is_not_reused(self):
        store = FakeStepStore()
        run = Counter({})
        ExecuteStep(store).execute(_ownership(), 0, "tool_call", "hash-0", run)
        ExecuteStep(store).execute(_ownership(), 0, "tool_call", "hash-0", run)
        assert run.calls == 2

    def test_lost_lease_rejects_the_write(self):
        store = FakeStepStore()
        store.lease_valid = False
        with pytest.raises(LeaseLostError):
            ExecuteStep(store).execute(
                _ownership(), 0, "tool_call", "hash-0", Counter({})
            )
        assert store.steps == []


class TestEnqueueJob:
    def test_passes_the_default_attempt_limit(self):
        seen = {}

        class Jobs:
            def enqueue(self, request, max_attempts):
                seen["max_attempts"] = max_attempts
                return EnqueueResult(job_id=uuid.uuid4(), created=True)

        request = EnqueueRequest(
            task_id=uuid.uuid4(), type="run_agent", idempotency_key="k-1"
        )
        assert EnqueueJob(Jobs()).execute(request).created is True
        assert seen["max_attempts"] == 3
