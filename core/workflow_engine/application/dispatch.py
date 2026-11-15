"""Dispatch ready tasks to the job queue."""

import logging

from core.contracts.task_queue import EnqueueRequest
from core.task_queue.application.enqueue_job import EnqueueJob
from core.workflow_engine.application.ports import AgentVersionResolverPort, TaskStorePort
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

    The job is pinned to the active version of the task's owner agent at this
    moment (data-model §2). A task with no owner, or whose owner has no active
    version, is not dispatched and stays ready.

    Safe to run repeatedly and from several workers at once.
    """

    def __init__(
        self,
        tasks: TaskStorePort,
        enqueue_job: EnqueueJob,
        agent_versions: AgentVersionResolverPort,
    ) -> None:
        self._tasks = tasks
        self._enqueue_job = enqueue_job
        self._agent_versions = agent_versions

    def execute(self) -> int:
        """Returns the number of tasks moved to running."""
        # revision returns to the ready flow. Its dependencies were accepted
        # when it first became ready, and accepted is terminal.
        for task in self._tasks.list_in_states([TaskState.REVISION]):
            self._tasks.transition(task.id, TaskState.REVISION, TaskState.READY)

        dispatched = 0
        for task in self._tasks.list_in_states([TaskState.READY]):
            version_id = (
                None
                if task.owner_agent_id is None
                else self._agent_versions.active_version_for(task.owner_agent_id)
            )
            if version_id is None:
                # TODO(orchestrator): assignment (TaskAssignment) belongs to the
                # Orchestrator; until a task has a runnable owner it waits here.
                _log.warning(
                    "workflow.task_not_dispatched task_id=%s owner_agent_id=%s "
                    "reason=%s",
                    task.id,
                    task.owner_agent_id,
                    "no_owner" if task.owner_agent_id is None else "no_active_agent_version",
                )
                continue
            # If the job already exists (a repeat of this step), its original
            # pin is kept: the version is fixed at first assignment.
            self._enqueue_job.execute(
                EnqueueRequest(
                    task_id=task.id,
                    type=TASK_JOB_TYPE,
                    idempotency_key=job_idempotency_key(task.id, task.revision_round),
                    pinned_agent_version=version_id,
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
