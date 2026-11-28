import uuid


class WorkflowError(Exception):
    """Base class for workflow rule violations."""


class TaskNotFoundError(WorkflowError):
    def __init__(self, task_id: uuid.UUID) -> None:
        super().__init__(f"task {task_id} does not exist")
        self.task_id = task_id


class InvalidTransitionError(WorkflowError):
    """Raised when a requested task state transition is not permitted."""

    def __init__(self, current: str, requested: str) -> None:
        super().__init__(f"Task: transition from '{current}' to '{requested}' is not allowed")
        self.current = current
        self.requested = requested


class ConcurrentTransitionError(WorkflowError):
    """The task left the expected state before the transition was written."""


class DependenciesNotAcceptedError(WorkflowError):
    def __init__(self, task_id: uuid.UUID, pending: list[uuid.UUID]) -> None:
        super().__init__(
            f"task {task_id} cannot become ready: "
            f"{len(pending)} dependency task(s) are not accepted"
        )
        self.task_id = task_id
        self.pending = pending


class DependencyCycleError(WorkflowError):
    """Adding the dependency would make a task depend on itself."""


class RecordValidationError(WorkflowError):
    """The payload does not match the schema of its record kind."""


class IndependentReviewError(WorkflowError):
    """The reviewer is an author of the work, or no author is known."""


class MissingEvidenceError(WorkflowError):
    """A task cannot be accepted without evidence."""
