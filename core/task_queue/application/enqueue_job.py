from core.contracts.task_queue import EnqueueRequest, EnqueueResult
from core.task_queue.application.ports import JobEnqueuePort
from core.task_queue.domain.policy import MAX_ATTEMPTS


class EnqueueJob:
    """Place a job on the queue. A repeated idempotency key returns the first job."""

    def __init__(self, jobs: JobEnqueuePort, max_attempts: int = MAX_ATTEMPTS) -> None:
        self._jobs = jobs
        self._max_attempts = max_attempts

    def execute(self, request: EnqueueRequest) -> EnqueueResult:
        return self._jobs.enqueue(request, self._max_attempts)
