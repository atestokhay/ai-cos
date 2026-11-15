"""Worker loop behaviour with in-memory ports and the stub executor."""

import threading
import uuid
from datetime import datetime, timedelta, timezone

from apps.worker.executor import PlannedStep, StubExecutor
from apps.worker.loop import WorkerLoop
from core.contracts.task_queue import JobClaimResult
from core.task_queue.application.claim_job import ClaimJob
from core.task_queue.application.complete_job import CompleteJob
from core.task_queue.application.execute_step import ExecuteStep
from core.task_queue.application.recover_expired import RecoverExpired
from core.task_queue.application.renew_lease import RenewLease
from core.task_queue.domain.exceptions import LeaseLostError, TransientExecutionError
from core.task_queue.domain.states import JobState
from core.task_queue.domain.steps import StepOutcome

_NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)


class FakeQueue:
    """One object implementing every port the loop needs."""

    def __init__(self, claims: list[JobClaimResult]) -> None:
        self.claims = list(claims)
        self.events: list[str] = []
        self.steps: list = []
        self.lease_valid = True
        self.renewed = threading.Event()

    def recover_expired(self, now=None):
        self.events.append("recover")
        return 0

    def claim(self, worker_id):
        self.events.append("claim")
        return self.claims.pop(0) if self.claims else None

    def renew(self, ownership):
        self.renewed.set()
        if not self.lease_valid:
            raise LeaseLostError("lost")
        return _NOW

    def find_prior(self, job_id, sequence, request_hash):
        return None

    def append(self, ownership, step):
        if not self.lease_valid:
            raise LeaseLostError("lost")
        self.steps.append(step)

    def mark_running(self, ownership):
        self.events.append("running")

    def succeed(self, ownership):
        if not self.lease_valid:
            raise LeaseLostError("lost")
        self.events.append("succeeded")

    def fail(self, ownership, retryable):
        self.events.append(f"failed:retryable={retryable}")
        return JobState.QUEUED if retryable else JobState.FAILED


def _claim() -> JobClaimResult:
    return JobClaimResult(
        job_id=uuid.uuid4(),
        run_id=uuid.uuid4(),
        task_id=uuid.uuid4(),
        job_type="stub",
        attempt_count=1,
        max_attempts=3,
        fencing_generation=1,
        lease_expiry=_NOW + timedelta(seconds=60),
    )


def _loop(queue: FakeQueue, executor, heartbeat_seconds: float = 60.0, **kwargs) -> WorkerLoop:
    return WorkerLoop(
        worker_id=uuid.uuid4(),
        claim_job=ClaimJob(queue),
        renew_lease=RenewLease(queue),
        execute_step=ExecuteStep(queue),
        complete_job=CompleteJob(queue),
        recover_expired=RecoverExpired(queue),
        executor=executor,
        heartbeat_seconds=heartbeat_seconds,
        poll_seconds=0.01,
        **kwargs,
    )


class _Executor:
    def __init__(self, *runs) -> None:
        self._runs = runs

    def plan(self, claim):
        return [
            PlannedStep(sequence=i, kind="tool_call", request_hash=f"h{i}", run=run)
            for i, run in enumerate(self._runs)
        ]


def test_idle_worker_recovers_then_finds_nothing():
    queue = FakeQueue([])
    assert _loop(queue, StubExecutor()).run_once() is False
    assert queue.events == ["recover", "claim"]


def test_claimed_job_runs_its_steps_and_succeeds():
    queue = FakeQueue([_claim()])
    assert _loop(queue, StubExecutor(steps=2)).run_once() is True
    assert queue.events == ["recover", "claim", "running", "succeeded"]
    assert [s.sequence for s in queue.steps] == [0, 1]
    assert queue.steps[0].result == {"simulated": True, "sequence": 0}


def test_stub_executor_is_deterministic_per_job():
    claim = _claim()
    first = StubExecutor(steps=2).plan(claim)
    second = StubExecutor(steps=2).plan(claim)
    assert [s.request_hash for s in first] == [s.request_hash for s in second]
    assert first[0].request_hash != first[1].request_hash


def test_transient_error_fails_the_run_as_retryable():
    def boom() -> StepOutcome:
        raise TransientExecutionError("provider 503")

    queue = FakeQueue([_claim()])
    _loop(queue, _Executor(boom)).run_once()
    assert queue.events[-1] == "failed:retryable=True"
    assert "succeeded" not in queue.events


def test_other_errors_are_not_retried():
    def boom() -> StepOutcome:
        raise ValueError("validation failure")

    queue = FakeQueue([_claim()])
    _loop(queue, _Executor(boom)).run_once()
    assert queue.events[-1] == "failed:retryable=False"


def test_zombie_worker_writes_nothing_after_losing_the_lease():
    queue = FakeQueue([_claim()])

    def lose_lease() -> StepOutcome:
        queue.lease_valid = False  # recovery took the job while the step ran
        return StepOutcome(result={"late": True})

    _loop(queue, _Executor(lose_lease)).run_once()

    assert queue.steps == []
    assert "succeeded" not in queue.events
    assert not any(e.startswith("failed") for e in queue.events)


def test_heartbeat_reporting_a_lost_lease_stops_the_run_before_the_next_step():
    queue = FakeQueue([_claim()])
    queue.lease_valid = False
    ran_second = []

    def first() -> StepOutcome:
        # wait until the heartbeat thread has seen the lost lease
        assert queue.renewed.wait(timeout=5)
        return StepOutcome()

    def second() -> StepOutcome:
        ran_second.append(True)
        return StepOutcome()

    _loop(queue, _Executor(first, second), heartbeat_seconds=0.01).run_once()

    assert ran_second == []
    assert "succeeded" not in queue.events


def test_run_forever_stops_when_asked():
    queue = FakeQueue([_claim()])
    stop = threading.Event()
    loop = _loop(queue, StubExecutor())
    thread = threading.Thread(target=loop.run_forever, args=(stop,))
    thread.start()
    stop.set()
    thread.join(timeout=5)
    assert not thread.is_alive()


def test_idle_steps_run_only_when_there_is_no_job_to_claim():
    calls: list[str] = []
    steps = (lambda: calls.append("dispatch") or 0, lambda: calls.append("sync") or 0)
    queue = FakeQueue([_claim()])
    loop = _loop(queue, StubExecutor(), idle_steps=steps)

    assert loop.run_once() is True  # a job was claimed: idle steps are skipped
    assert calls == []
    assert loop.run_once() is False  # idle: both steps ran and did nothing
    assert calls == ["dispatch", "sync"]


def test_idle_step_that_did_work_keeps_the_loop_from_waiting():
    queue = FakeQueue([])
    assert _loop(queue, StubExecutor(), idle_steps=(lambda: 2,)).run_once() is True


def test_a_failing_idle_step_does_not_stop_the_others():
    calls: list[str] = []

    def broken() -> int:
        raise RuntimeError("database unavailable")

    loop = _loop(
        FakeQueue([]), StubExecutor(), idle_steps=(broken, lambda: calls.append("sync") or 1)
    )
    assert loop.run_once() is True
    assert calls == ["sync"]


def test_success_hook_runs_after_the_job_is_committed():
    queue = FakeQueue([_claim()])
    seen = []
    loop = _loop(
        queue, StubExecutor(), on_job_succeeded=lambda claim: seen.append(list(queue.events))
    )
    loop.run_once()
    assert seen == [["recover", "claim", "running", "succeeded"]]


def test_success_hook_is_not_called_for_a_failed_or_lost_job():
    def boom() -> StepOutcome:
        raise ValueError("validation failure")

    seen = []
    _loop(
        FakeQueue([_claim()]), _Executor(boom), on_job_succeeded=seen.append
    ).run_once()

    lost = FakeQueue([_claim()])
    lost.lease_valid = False
    _loop(lost, StubExecutor(), on_job_succeeded=seen.append).run_once()
    assert seen == []


def test_a_failing_success_hook_does_not_break_the_loop():
    def hook(claim) -> None:
        raise RuntimeError("record store unavailable")

    queue = FakeQueue([_claim()])
    assert _loop(queue, StubExecutor(), on_job_succeeded=hook).run_once() is True
    assert queue.events[-1] == "succeeded"
