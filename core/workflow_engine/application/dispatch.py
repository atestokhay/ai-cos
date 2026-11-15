"""Dispatch ready tasks to the job queue."""

import logging

from core.contracts.task_queue import EnqueueRequest
from core.task_queue.application.enqueue_job import EnqueueJob
from core.workflow_engine.application.ports import TaskStorePort
from core.workflow_engine.domain.rules import TASK_JOB_TYPE, job_idempotency_key
from core.workflow_engine.domain.states import TaskState

_log = logging.getLogger(__name__)


class DispatchReadyTasks:
    """ready → running, creating the task's job.

    The enqueue and the task update are two transactions, in this order on
    purpose. A crash in between leaves "ready, job exists"; running this step
    again enqueues with the same idempotency key, gets the existing job back
    and completes the update. The opposite order could leave "running, no
    job", which nothing would ever notice.

    Safe to run repeatedly and from several workers at once.
    """

    def __init__(self, tasks: TaskStorePort, enqueue_job: EnqueueJob) -> None:
        self._tasks = tasks
        self._enqueue_job = enqueue_job

    def execute(self) -> int:
        """Returns the number of tasks moved to running."""
        # revision returns to the ready flow. Its dependencies were accepted
        # when it first became ready, and accepted is terminal.
        for task in self._tasks.list_in_states([TaskState.REVISION]):
            self._tasks.transition(task.id, TaskState.REVISION, TaskState.READY)

        dispatched = 0
        for task in self._tasks.list_in_states([TaskState.READY]):
            self._enqueue_job.execute(
                EnqueueRequest(
                    task_id=task.id,
                    type=TASK_JOB_TYPE,
                    idempotency_key=job_idempotency_key(task.id, task.revision_round),
                )
            )
            if self._tasks.transition(task.id, TaskState.READY, TaskState.RUNNING):
                dispatched += 1
                _log.info(
                    "workflow.task_dispatched task_id=%s round=%s",
                    task.id,
                    task.revision_round,
                )
        return dispatched
