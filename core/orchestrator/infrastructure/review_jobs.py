"""JobEnqueuerPort: review jobs go through the task queue's EnqueueJob."""

import uuid

from core.contracts.task_queue import EnqueueRequest
from core.task_queue.application.enqueue_job import EnqueueJob
from core.workflow_engine.domain.entities import Task
from core.workflow_engine.domain.rules import REVIEW_JOB_TYPE, review_idempotency_key


class QueueReviewJobs:
    def __init__(self, enqueue_job: EnqueueJob) -> None:
        self._enqueue_job = enqueue_job

    def enqueue_review(self, task: Task, manager_version_id: uuid.UUID) -> bool:
        result = self._enqueue_job.execute(
            EnqueueRequest(
                task_id=task.id,
                type=REVIEW_JOB_TYPE,
                idempotency_key=review_idempotency_key(
                    task.id, task.revision_round, task.dispatch_seq
                ),
                pinned_agent_version=manager_version_id,
            )
        )
        return result.created
