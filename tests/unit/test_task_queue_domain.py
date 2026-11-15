"""Unit tests for core.task_queue domain: state machines, entities, lease/fencing."""

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from core.task_queue.domain.entities import Job, Run, Step, Task, TaskRequirement, Worker
from core.task_queue.domain.exceptions import (
    AttemptLimitReachedError,
    EmergencyActiveError,
    InvalidTransitionError,
    LeaseLostError,
)
from core.task_queue.domain.lease import LeaseOwnership, validate_lease
from core.task_queue.domain.states import (
    JobState,
    RunState,
    TaskState,
    WorkerState,
    is_terminal,
    job_transition,
    run_transition,
    task_transition,
    worker_transition,
)

_NOW = datetime(2026, 11, 4, 12, 0, 0, tzinfo=timezone.utc)
_FUTURE = _NOW + timedelta(seconds=60)
_PAST = _NOW - timedelta(seconds=1)


# ---------------------------------------------------------------------------
# Task state machine
# ---------------------------------------------------------------------------


class TestTaskTransitions:
    def test_proposed_to_ready(self):
        assert task_transition(TaskState.PROPOSED, TaskState.READY) == TaskState.READY

    def test_proposed_to_cancelled(self):
        assert task_transition(TaskState.PROPOSED, TaskState.CANCELLED) == TaskState.CANCELLED

    def test_ready_to_running(self):
        assert task_transition(TaskState.READY, TaskState.RUNNING) == TaskState.RUNNING

    def test_running_to_in_review(self):
        assert task_transition(TaskState.RUNNING, TaskState.IN_REVIEW) == TaskState.IN_REVIEW

    def test_running_to_blocked(self):
        assert task_transition(TaskState.RUNNING, TaskState.BLOCKED) == TaskState.BLOCKED

    def test_running_to_failed(self):
        assert task_transition(TaskState.RUNNING, TaskState.FAILED) == TaskState.FAILED

    def test_in_review_to_accepted(self):
        assert task_transition(TaskState.IN_REVIEW, TaskState.ACCEPTED) == TaskState.ACCEPTED

    def test_in_review_to_revision(self):
        assert task_transition(TaskState.IN_REVIEW, TaskState.REVISION) == TaskState.REVISION

    def test_revision_to_ready(self):
        assert task_transition(TaskState.REVISION, TaskState.READY) == TaskState.READY

    def test_blocked_to_ready(self):
        assert task_transition(TaskState.BLOCKED, TaskState.READY) == TaskState.READY

    def test_proposed_to_running_is_invalid(self):
        with pytest.raises(InvalidTransitionError) as exc_info:
            task_transition(TaskState.PROPOSED, TaskState.RUNNING)
        assert "proposed" in str(exc_info.value)
        assert "running" in str(exc_info.value)

    def test_accepted_has_no_valid_transitions(self):
        for s in TaskState:
            if s != TaskState.ACCEPTED:
                with pytest.raises(InvalidTransitionError):
                    task_transition(TaskState.ACCEPTED, s)

    def test_failed_is_terminal(self):
        assert is_terminal(TaskState.FAILED)

    def test_cancelled_is_terminal(self):
        assert is_terminal(TaskState.CANCELLED)

    def test_proposed_is_not_terminal(self):
        assert not is_terminal(TaskState.PROPOSED)

    def test_running_cannot_go_to_proposed(self):
        with pytest.raises(InvalidTransitionError):
            task_transition(TaskState.RUNNING, TaskState.PROPOSED)


# ---------------------------------------------------------------------------
# Job state machine
# ---------------------------------------------------------------------------


class TestJobTransitions:
    def test_queued_to_leased(self):
        assert job_transition(JobState.QUEUED, JobState.LEASED) == JobState.LEASED

    def test_queued_to_cancelled(self):
        assert job_transition(JobState.QUEUED, JobState.CANCELLED) == JobState.CANCELLED

    def test_leased_to_running(self):
        assert job_transition(JobState.LEASED, JobState.RUNNING) == JobState.RUNNING

    def test_leased_to_queued_recovery(self):
        # Recovery re-queues a leased job when lease expires and attempts remain.
        assert job_transition(JobState.LEASED, JobState.QUEUED) == JobState.QUEUED

    def test_leased_to_dead_at_attempt_limit(self):
        assert job_transition(JobState.LEASED, JobState.DEAD) == JobState.DEAD

    def test_running_to_succeeded(self):
        assert job_transition(JobState.RUNNING, JobState.SUCCEEDED) == JobState.SUCCEEDED

    def test_running_to_failed(self):
        assert job_transition(JobState.RUNNING, JobState.FAILED) == JobState.FAILED

    def test_queued_to_succeeded_is_invalid(self):
        with pytest.raises(InvalidTransitionError):
            job_transition(JobState.QUEUED, JobState.SUCCEEDED)

    def test_succeeded_is_terminal(self):
        assert is_terminal(JobState.SUCCEEDED)

    def test_dead_is_terminal(self):
        assert is_terminal(JobState.DEAD)

    def test_running_to_queued_on_lease_loss_or_transient_failure(self):
        assert job_transition(JobState.RUNNING, JobState.QUEUED) == JobState.QUEUED

    def test_running_to_dead(self):
        assert job_transition(JobState.RUNNING, JobState.DEAD) == JobState.DEAD

    def test_invalid_transition_error_attributes(self):
        with pytest.raises(InvalidTransitionError) as exc_info:
            job_transition(JobState.SUCCEEDED, JobState.QUEUED)
        err = exc_info.value
        assert err.entity == "Job"
        assert err.current == "succeeded"
        assert err.requested == "queued"


# ---------------------------------------------------------------------------
# Run state machine
# ---------------------------------------------------------------------------


class TestRunTransitions:
    def test_queued_to_leased(self):
        assert run_transition(RunState.QUEUED, RunState.LEASED) == RunState.LEASED

    def test_leased_to_running(self):
        assert run_transition(RunState.LEASED, RunState.RUNNING) == RunState.RUNNING

    def test_leased_to_lost_on_recovery(self):
        assert run_transition(RunState.LEASED, RunState.LOST) == RunState.LOST

    def test_running_to_lost_when_lease_expires(self):
        assert run_transition(RunState.RUNNING, RunState.LOST) == RunState.LOST

    def test_running_to_succeeded(self):
        assert run_transition(RunState.RUNNING, RunState.SUCCEEDED) == RunState.SUCCEEDED

    def test_running_to_timed_out(self):
        assert run_transition(RunState.RUNNING, RunState.TIMED_OUT) == RunState.TIMED_OUT

    def test_running_to_cancelled(self):
        assert run_transition(RunState.RUNNING, RunState.CANCELLED) == RunState.CANCELLED

    def test_lost_is_terminal(self):
        assert is_terminal(RunState.LOST)

    def test_succeeded_is_terminal(self):
        assert is_terminal(RunState.SUCCEEDED)

    def test_queued_cannot_go_to_succeeded(self):
        with pytest.raises(InvalidTransitionError):
            run_transition(RunState.QUEUED, RunState.SUCCEEDED)

    def test_running_cannot_go_to_leased(self):
        with pytest.raises(InvalidTransitionError):
            run_transition(RunState.RUNNING, RunState.LEASED)


# ---------------------------------------------------------------------------
# Worker state machine
# ---------------------------------------------------------------------------


class TestWorkerTransitions:
    def test_idle_to_busy(self):
        assert worker_transition(WorkerState.IDLE, WorkerState.BUSY) == WorkerState.BUSY

    def test_idle_to_draining(self):
        assert worker_transition(WorkerState.IDLE, WorkerState.DRAINING) == WorkerState.DRAINING

    def test_busy_to_idle(self):
        assert worker_transition(WorkerState.BUSY, WorkerState.IDLE) == WorkerState.IDLE

    def test_busy_to_draining(self):
        assert worker_transition(WorkerState.BUSY, WorkerState.DRAINING) == WorkerState.DRAINING

    def test_draining_to_dead(self):
        assert worker_transition(WorkerState.DRAINING, WorkerState.DEAD) == WorkerState.DEAD

    def test_dead_is_terminal(self):
        assert is_terminal(WorkerState.DEAD)

    def test_dead_cannot_transition(self):
        for s in WorkerState:
            if s != WorkerState.DEAD:
                with pytest.raises(InvalidTransitionError):
                    worker_transition(WorkerState.DEAD, s)

    def test_draining_cannot_go_to_idle(self):
        with pytest.raises(InvalidTransitionError):
            worker_transition(WorkerState.DRAINING, WorkerState.IDLE)


# ---------------------------------------------------------------------------
# Entity invariants
# ---------------------------------------------------------------------------


def _make_job(**overrides) -> Job:
    defaults = dict(
        id="job-1",
        task_id="task-1",
        type="run_agent",
        state=JobState.QUEUED,
        attempt_count=0,
        max_attempts=3,
        idempotency_key="idem-1",
        run_after=_NOW,
        fencing_generation=0,
    )
    return Job(**{**defaults, **overrides})


def _make_run(**overrides) -> Run:
    defaults = dict(
        id="run-1",
        job_id="job-1",
        fencing_generation=1,
        state=RunState.LEASED,
        steps_used=0,
        tokens=0,
    )
    return Run(**{**defaults, **overrides})


class TestJobInvariants:
    def test_valid_job_construction(self):
        job = _make_job()
        assert job.attempt_count == 0
        assert job.fencing_generation == 0

    def test_max_attempts_must_be_positive(self):
        with pytest.raises(ValueError, match="max_attempts"):
            _make_job(max_attempts=0)

    def test_attempt_count_cannot_be_negative(self):
        with pytest.raises(ValueError, match="attempt_count"):
            _make_job(attempt_count=-1)

    def test_fencing_generation_cannot_be_negative(self):
        with pytest.raises(ValueError, match="fencing_generation"):
            _make_job(fencing_generation=-1)

    def test_job_is_frozen(self):
        job = _make_job()
        with pytest.raises((AttributeError, TypeError)):
            job.state = JobState.LEASED  # type: ignore[misc]


class TestRunInvariants:
    def test_valid_run_construction(self):
        run = _make_run()
        assert run.fencing_generation == 1

    def test_fencing_generation_cannot_be_negative(self):
        with pytest.raises(ValueError, match="fencing_generation"):
            _make_run(fencing_generation=-1)

    def test_steps_used_cannot_be_negative(self):
        with pytest.raises(ValueError, match="steps_used"):
            _make_run(steps_used=-1)

    def test_tokens_cannot_be_negative(self):
        with pytest.raises(ValueError, match="tokens"):
            _make_run(tokens=-1)

    def test_run_is_frozen(self):
        run = _make_run()
        with pytest.raises((AttributeError, TypeError)):
            run.state = RunState.RUNNING  # type: ignore[misc]


class TestStepInvariants:
    def test_valid_model_call(self):
        step = Step(id="s-1", run_id="run-1", sequence=0, kind="model_call",
                    request_hash="abc")
        assert step.kind == "model_call"

    def test_valid_tool_call(self):
        step = Step(id="s-2", run_id="run-1", sequence=1, kind="tool_call",
                    request_hash="def")
        assert step.kind == "tool_call"

    def test_invalid_kind_raises(self):
        with pytest.raises(ValueError, match="kind"):
            Step(id="s-3", run_id="run-1", sequence=0, kind="unknown",
                 request_hash="ghi")

    def test_negative_sequence_raises(self):
        with pytest.raises(ValueError, match="sequence"):
            Step(id="s-4", run_id="run-1", sequence=-1, kind="model_call",
                 request_hash="jkl")


class TestTaskRequirement:
    def test_many_to_many_row(self):
        req = TaskRequirement(task_id="task-1", requirement_id=uuid.uuid4())
        assert req.task_id == "task-1"


# ---------------------------------------------------------------------------
# Lease ownership and fencing validation
# ---------------------------------------------------------------------------


def _make_ownership(**overrides) -> LeaseOwnership:
    defaults = dict(
        job_id="job-1",
        run_id="run-1",
        worker_id="worker-1",
        fencing_generation=5,
        lease_expiry=_FUTURE,
    )
    return LeaseOwnership(**{**defaults, **overrides})


def _make_leased_job(**overrides) -> Job:
    defaults = dict(
        id="job-1",
        task_id="task-1",
        type="run_agent",
        state=JobState.LEASED,
        attempt_count=1,
        max_attempts=3,
        idempotency_key="idem-1",
        run_after=_NOW,
        fencing_generation=5,
        worker_id="worker-1",
        lease_expiry=_FUTURE,
    )
    return Job(**{**defaults, **overrides})


class TestValidateLease:
    def test_valid_ownership_passes(self):
        validate_lease(_make_ownership(), _make_leased_job(), _NOW)

    def test_valid_running_state_passes(self):
        # validate_lease accepts both LEASED and RUNNING states
        validate_lease(
            _make_ownership(),
            _make_leased_job(state=JobState.RUNNING),
            _NOW,
        )

    def test_worker_id_mismatch_raises(self):
        with pytest.raises(LeaseLostError, match="worker mismatch"):
            validate_lease(
                _make_ownership(worker_id="worker-1"),
                _make_leased_job(worker_id="worker-2"),
                _NOW,
            )

    def test_fencing_generation_mismatch_raises(self):
        with pytest.raises(LeaseLostError, match="fencing generation"):
            validate_lease(
                _make_ownership(fencing_generation=5),
                _make_leased_job(fencing_generation=6),
                _NOW,
            )

    def test_wrong_job_state_raises(self):
        with pytest.raises(LeaseLostError, match="state"):
            validate_lease(
                _make_ownership(),
                _make_leased_job(state=JobState.QUEUED),
                _NOW,
            )

    def test_expired_lease_raises(self):
        with pytest.raises(LeaseLostError, match="expired"):
            validate_lease(
                _make_ownership(),
                _make_leased_job(lease_expiry=_PAST),
                _NOW,
            )

    def test_null_lease_expiry_raises(self):
        with pytest.raises(LeaseLostError, match="expired"):
            validate_lease(
                _make_ownership(),
                _make_leased_job(lease_expiry=None),
                _NOW,
            )

    def test_job_id_mismatch_raises(self):
        with pytest.raises(LeaseLostError, match="job id mismatch"):
            validate_lease(
                _make_ownership(job_id="job-1"),
                _make_leased_job(id="job-2"),
                _NOW,
            )

    def test_dead_job_state_raises(self):
        with pytest.raises(LeaseLostError):
            validate_lease(
                _make_ownership(),
                _make_leased_job(state=JobState.DEAD),
                _NOW,
            )

    def test_lease_expiry_at_exact_now_raises(self):
        # lease_expiry <= now is expired; boundary condition
        with pytest.raises(LeaseLostError, match="expired"):
            validate_lease(
                _make_ownership(),
                _make_leased_job(lease_expiry=_NOW),
                _NOW,
            )


# ---------------------------------------------------------------------------
# Exception types
# ---------------------------------------------------------------------------


class TestExceptions:
    def test_invalid_transition_error_message(self):
        err = InvalidTransitionError("Job", "succeeded", "queued")
        assert "Job" in str(err)
        assert "succeeded" in str(err)
        assert "queued" in str(err)

    def test_lease_lost_error_is_exception(self):
        err = LeaseLostError("test message")
        assert isinstance(err, Exception)
        assert "test message" in str(err)

    def test_emergency_active_error_is_exception(self):
        assert issubclass(EmergencyActiveError, Exception)

    def test_attempt_limit_reached_error_is_exception(self):
        assert issubclass(AttemptLimitReachedError, Exception)
