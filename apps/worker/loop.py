"""Worker loop: recover expired leases, claim a job, run it under a heartbeat.
When there is no job to claim, it runs its idle steps (workflow dispatch and
task/job synchronisation) inside the same polling loop.

The claim transaction is committed before any step runs, so no row lock is held
while work is in progress. Ownership during the run rests on the lease, renewed
by a heartbeat thread, and on the fencing guards applied to every write.
"""

import logging
import threading
import uuid
from collections.abc import Callable, Sequence

from apps.worker.executor import JobExecutor
from core.contracts.task_queue import JobClaimResult
from core.task_queue.application.claim_job import ClaimJob, ownership_of
from core.task_queue.application.complete_job import CompleteJob
from core.task_queue.application.execute_step import ExecuteStep
from core.task_queue.application.recover_expired import RecoverExpired
from core.task_queue.application.renew_lease import RenewLease
from core.task_queue.domain.exceptions import (
    EmergencyActiveError,
    LeaseLostError,
    TransientExecutionError,
)
from core.task_queue.domain.lease import LeaseOwnership

_log = logging.getLogger(__name__)


class WorkerLoop:
    def __init__(
        self,
        *,
        worker_id: uuid.UUID,
        claim_job: ClaimJob,
        renew_lease: RenewLease,
        execute_step: ExecuteStep,
        complete_job: CompleteJob,
        recover_expired: RecoverExpired,
        executor: JobExecutor,
        heartbeat_seconds: float,
        poll_seconds: float,
        on_job_succeeded: Callable[[JobClaimResult], None] | None = None,
        idle_steps: Sequence[Callable[[], int]] = (),
    ) -> None:
        self._worker_id = worker_id
        self._claim_job = claim_job
        self._renew_lease = renew_lease
        self._execute_step = execute_step
        self._complete_job = complete_job
        self._recover_expired = recover_expired
        self._executor = executor
        self._heartbeat_seconds = heartbeat_seconds
        self._poll_seconds = poll_seconds
        self._on_job_succeeded = on_job_succeeded
        self._idle_steps = tuple(idle_steps)

    def run_forever(self, stop: threading.Event) -> None:
        while not stop.is_set():
            try:
                worked = self.run_once()
            except EmergencyActiveError:
                _log.warning("worker.emergency_active no new leases are taken")
                worked = False
            except Exception:
                # A database or lock error here is transient; try again later.
                _log.exception("worker.iteration_failed")
                worked = False
            if not worked:
                stop.wait(self._poll_seconds)

    def run_once(self) -> bool:
        """Recover expired leases, then claim and run one job.

        With no job to claim, run the idle steps instead. Returns False only
        when nothing at all was done, which tells the caller to wait before
        polling again.
        """
        self._recover_expired.execute()
        claim = self._claim_job.execute(self._worker_id)
        if claim is None:
            return self._run_idle_steps()
        self._process(claim)
        return True

    def _run_idle_steps(self) -> bool:
        did_work = False
        for step in self._idle_steps:
            try:
                did_work = bool(step()) or did_work
            except Exception:
                # One failing step must not stop the others or the loop.
                _log.exception("worker.idle_step_failed")
        return did_work

    def _process(self, claim: JobClaimResult) -> None:
        ownership = ownership_of(claim, self._worker_id)
        lost = threading.Event()
        done = threading.Event()
        heartbeat = threading.Thread(
            target=self._heartbeat,
            args=(ownership, lost, done),
            name=f"heartbeat-{claim.job_id}",
            daemon=True,
        )
        heartbeat.start()
        try:
            self._run(claim, ownership, lost)
        except LeaseLostError:
            # Another worker or recovery owns the job now. Write nothing more.
            _log.warning(
                "worker.lease_lost job_id=%s run_id=%s", claim.job_id, claim.run_id
            )
        finally:
            done.set()
            heartbeat.join()

    def _run(
        self, claim: JobClaimResult, ownership: LeaseOwnership, lost: threading.Event
    ) -> None:
        self._complete_job.mark_running(ownership)
        try:
            def run_step(sequence, kind, request_hash, run):
                # Checked before every step: a worker that lost its lease stops
                # before it calls a model or a tool again.
                if lost.is_set():
                    raise LeaseLostError(f"job {claim.job_id}: heartbeat lost the lease")
                return self._execute_step.execute(ownership, sequence, kind, request_hash, run)

            self._executor.run(claim, run_step)
            if lost.is_set():
                raise LeaseLostError(f"job {claim.job_id}: heartbeat lost the lease")
        except LeaseLostError:
            raise
        except TransientExecutionError:
            state = self._complete_job.fail(ownership, retryable=True)
            _log.warning("worker.job_failed job_id=%s retryable=True state=%s",
                         claim.job_id, state.value)
            return
        except Exception:
            _log.exception("worker.job_failed job_id=%s retryable=False", claim.job_id)
            self._complete_job.fail(ownership, retryable=False)
            return
        # Fenced final write: rejected if the lease or generation changed.
        self._complete_job.succeed(ownership)
        _log.info("worker.job_succeeded job_id=%s run_id=%s", claim.job_id, claim.run_id)
        if self._on_job_succeeded is not None:
            try:
                self._on_job_succeeded(claim)
            except Exception:
                # The job is already committed as succeeded. The idle sweep
                # carries the outcome over to the task if this hook failed.
                _log.exception("worker.on_job_succeeded_failed job_id=%s", claim.job_id)

    def _heartbeat(
        self, ownership: LeaseOwnership, lost: threading.Event, done: threading.Event
    ) -> None:
        while not done.wait(self._heartbeat_seconds):
            try:
                self._renew_lease.execute(ownership)
            except LeaseLostError:
                lost.set()
                return
            except Exception:
                # Transient database error: the next beat retries. If the lease
                # runs out meanwhile, the fencing guards reject our writes.
                _log.exception("worker.heartbeat_failed job_id=%s", ownership.job_id)
