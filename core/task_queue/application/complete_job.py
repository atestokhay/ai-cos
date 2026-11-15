from core.task_queue.application.ports import JobCompletionPort
from core.task_queue.domain.lease import LeaseOwnership
from core.task_queue.domain.states import JobState


class CompleteJob:
    """Fenced run and job state changes for the worker that holds the lease."""

    def __init__(self, completion: JobCompletionPort) -> None:
        self._completion = completion

    def mark_running(self, ownership: LeaseOwnership) -> None:
        self._completion.mark_running(ownership)

    def succeed(self, ownership: LeaseOwnership) -> None:
        self._completion.succeed(ownership)

    def fail(self, ownership: LeaseOwnership, retryable: bool) -> JobState:
        return self._completion.fail(ownership, retryable)
