"""Dependency gate: a task becomes ready only when every task it depends on
is accepted."""

import uuid

from core.workflow_engine.application.ports import DependencyStorePort, TaskStorePort
from core.workflow_engine.domain.exceptions import (
    ConcurrentTransitionError,
    DependenciesNotAcceptedError,
    DependencyCycleError,
    InvalidTransitionError,
    TaskNotFoundError,
)
from core.workflow_engine.domain.states import TaskState, task_transition


class AddDependency:
    def __init__(self, dependencies: DependencyStorePort) -> None:
        self._dependencies = dependencies

    def execute(self, task_id: uuid.UUID, depends_on_task_id: uuid.UUID) -> None:
        if task_id == depends_on_task_id:
            raise DependencyCycleError(f"task {task_id} cannot depend on itself")
        if self._dependencies.would_create_cycle(task_id, depends_on_task_id):
            raise DependencyCycleError(
                f"task {depends_on_task_id} already depends on task {task_id}"
            )
        self._dependencies.add(task_id, depends_on_task_id)


class MarkReady:
    """proposed → ready. Explicit: making a task ready is a decision of whoever
    owns the plan, so nothing promotes proposed tasks automatically.

    TODO(orchestrator): also require a Requirement link (data-model §3); the
    Requirement schema does not exist yet.
    """

    def __init__(self, tasks: TaskStorePort) -> None:
        self._tasks = tasks

    def execute(self, task_id: uuid.UUID) -> None:
        task = self._tasks.get(task_id)
        if task is None:
            raise TaskNotFoundError(task_id)
        if task.state is not TaskState.PROPOSED:
            raise InvalidTransitionError(task.state.value, TaskState.READY.value)
        task_transition(task.state, TaskState.READY)

        pending = self._tasks.unaccepted_dependencies(task_id)
        if pending:
            raise DependenciesNotAcceptedError(task_id, pending)
        # accepted is terminal, so a dependency cannot stop being accepted
        # between the check and the write.
        if not self._tasks.transition(task_id, TaskState.PROPOSED, TaskState.READY):
            raise ConcurrentTransitionError(f"task {task_id} is no longer proposed")
