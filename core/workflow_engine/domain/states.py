"""Task state machine (data-model §8, business-rules §6.1).

Only the runtime changes task state. The transition table is pure; call
task_transition() to validate a move.

The documents name the side states (blocked, revision, failed, cancelled) but
not every edge into and out of them; the edges below are the implemented
interpretation (ADR-0006).
"""

from enum import Enum

from core.workflow_engine.domain.exceptions import InvalidTransitionError


class TaskState(str, Enum):
    PROPOSED = "proposed"
    READY = "ready"
    RUNNING = "running"
    IN_REVIEW = "in_review"
    ACCEPTED = "accepted"
    BLOCKED = "blocked"
    REVISION = "revision"
    FAILED = "failed"
    CANCELLED = "cancelled"


_TRANSITIONS: dict[TaskState, frozenset[TaskState]] = {
    TaskState.PROPOSED: frozenset({TaskState.READY, TaskState.CANCELLED}),
    TaskState.READY: frozenset({TaskState.RUNNING, TaskState.CANCELLED}),
    TaskState.RUNNING: frozenset(
        {TaskState.IN_REVIEW, TaskState.BLOCKED, TaskState.FAILED, TaskState.CANCELLED}
    ),
    # blocked: a third change request after two revision rounds (escalation)
    TaskState.IN_REVIEW: frozenset(
        {TaskState.ACCEPTED, TaskState.REVISION, TaskState.BLOCKED, TaskState.FAILED}
    ),
    TaskState.ACCEPTED: frozenset(),
    TaskState.BLOCKED: frozenset({TaskState.READY, TaskState.CANCELLED}),
    # revision returns to the ready flow; the two-round limit is in review.py
    TaskState.REVISION: frozenset({TaskState.READY, TaskState.CANCELLED}),
    # The founder's retry (api-spec §3.4) releases a failed task with a new job.
    TaskState.FAILED: frozenset({TaskState.READY}),
    TaskState.CANCELLED: frozenset(),
}


def task_transition(current: TaskState, requested: TaskState) -> TaskState:
    if requested not in _TRANSITIONS[current]:
        raise InvalidTransitionError(current.value, requested.value)
    return requested


def is_terminal(state: TaskState) -> bool:
    """The runtime moves the task no further. A failed task leaves this state
    only by an explicit founder retry."""
    return state is TaskState.FAILED or not _TRANSITIONS[state]
