"""Abstract ports for the workflow_engine application layer."""

import uuid
from collections.abc import Sequence
from typing import Protocol

from core.contracts.records import RecordKind
from core.task_queue.domain.states import JobState
from core.workflow_engine.domain.entities import Evidence, Record, Task
from core.workflow_engine.domain.states import TaskState


class TaskStorePort(Protocol):
    def get(self, task_id: uuid.UUID) -> Task | None: ...

    def list_in_states(self, states: Sequence[TaskState]) -> list[Task]: ...

    def transition(
        self,
        task_id: uuid.UUID,
        expected: TaskState,
        new: TaskState,
        revision_round: int | None = None,
    ) -> bool:
        """Move the task from expected to new. False if it was no longer in
        the expected state (another writer got there first)."""
        ...

    def unaccepted_dependencies(self, task_id: uuid.UUID) -> list[uuid.UUID]:
        """Ids of the tasks this task depends on that are not accepted."""
        ...

    def release(self, task_id: uuid.UUID, expected: TaskState) -> bool:
        """blocked or failed → ready, bumping dispatch_seq so the next job is
        a new one. False if the task was no longer in the expected state."""
        ...


class DependencyStorePort(Protocol):
    def add(self, task_id: uuid.UUID, depends_on_task_id: uuid.UUID) -> None: ...

    def would_create_cycle(
        self, task_id: uuid.UUID, depends_on_task_id: uuid.UUID
    ) -> bool: ...


class RecordStorePort(Protocol):
    def append(self, record: Record) -> None: ...

    def append_with_transition(
        self,
        record: Record,
        expected: TaskState,
        new: TaskState,
        revision_round: int | None = None,
    ) -> bool:
        """Write the record and the task transition in one transaction. False,
        and nothing written, if the task was no longer in the expected state."""
        ...

    def authors(self, task_id: uuid.UUID) -> frozenset[str]:
        """Senders of the task's Report records."""
        ...

    def list_for_task(self, task_id: uuid.UUID) -> list[Record]:
        """The task's records that were not rejected, oldest first."""
        ...

    def exists_for_job(self, job_id: uuid.UUID, kind: RecordKind) -> bool:
        """True if any run of the job already wrote a record of this kind."""
        ...


class EvidenceStorePort(Protocol):
    def add(self, evidence: Evidence) -> None: ...
    def exists_for(self, task_id: uuid.UUID) -> bool: ...


class AgentVersionResolverPort(Protocol):
    def active_version_for(self, agent_id: uuid.UUID) -> uuid.UUID | None:
        """Id of the agent's active version, or None if it has none."""
        ...


class TaskNotifierPort(Protocol):
    """Told after a record has moved a task. Must not raise: a notification
    never undoes or blocks the transition."""

    def task_blocked(self, task: Task, reason: str) -> None: ...
    def task_accepted(self, task: Task) -> None: ...


class PausePort(Protocol):
    def pause_reason(self, task: Task) -> str | None:
        """Why the founder's pause holds this task back, or None."""
        ...


class JobStatusPort(Protocol):
    def state_by_idempotency_key(self, idempotency_key: str) -> JobState | None: ...
