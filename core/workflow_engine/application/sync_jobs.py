"""Carry a finished job's outcome over to its task."""

import logging
import uuid

from core.contracts.records import RecordKind, RecordStatus
from core.foundation.ids import new_uuid7
from core.workflow_engine.application.ports import (
    JobStatusPort,
    RecordStorePort,
    TaskStorePort,
)
from core.workflow_engine.domain.entities import Record, Task
from core.workflow_engine.domain.rules import (
    RUNTIME_SENDER,
    job_idempotency_key,
    task_state_for_job,
)
from core.workflow_engine.domain.states import TaskState

_log = logging.getLogger(__name__)


class SyncTasksWithJobs:
    """running → in_review / failed / cancelled, from the task's job state.

    Idempotent. The worker calls it right after finishing a job; if it dies
    before that, the next sweep catches the task. A task still `ready` whose
    job has already finished (the dispatch crash window) is handled too.
    """

    def __init__(
        self, tasks: TaskStorePort, jobs: JobStatusPort, records: RecordStorePort
    ) -> None:
        self._tasks = tasks
        self._jobs = jobs
        self._records = records

    def execute(self) -> int:
        """Sweep every ready or running task. Returns how many changed state."""
        changed = 0
        for task in self._tasks.list_in_states([TaskState.READY, TaskState.RUNNING]):
            if self._sync(task):
                changed += 1
        return changed

    def execute_for(self, task_id: uuid.UUID) -> bool:
        task = self._tasks.get(task_id)
        return task is not None and self._sync(task)

    def _sync(self, task: Task) -> bool:
        if task.state not in (TaskState.READY, TaskState.RUNNING):
            return False
        job_state = self._jobs.state_by_idempotency_key(
            job_idempotency_key(task.id, task.revision_round, task.dispatch_seq)
        )
        target = None if job_state is None else task_state_for_job(job_state)
        if target is None:
            return False  # no job yet, or the job is still in progress

        if task.state is TaskState.READY:
            # The job finished before dispatch recorded the task as running.
            if not self._tasks.transition(task.id, TaskState.READY, TaskState.RUNNING):
                return False

        if target is TaskState.IN_REVIEW:
            request = Record(
                id=new_uuid7(),
                task_id=task.id,
                kind=RecordKind.REVIEW_REQUEST,
                payload={},
                sender=RUNTIME_SENDER,
                status=RecordStatus.APPLIED,
            )
            moved = self._records.append_with_transition(
                request, TaskState.RUNNING, TaskState.IN_REVIEW
            )
        else:
            moved = self._tasks.transition(task.id, TaskState.RUNNING, target)
        if moved:
            _log.info(
                "workflow.task_synced task_id=%s job_state=%s task_state=%s",
                task.id,
                job_state.value,
                target.value,
            )
        return moved
