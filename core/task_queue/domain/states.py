"""State machines for Task, Job, Run and Worker domain entities.

All transition logic is pure (no I/O). Call `transition()` to validate and
return the next state; it raises InvalidTransitionError on illegal moves.
"""

from enum import Enum

from core.task_queue.domain.exceptions import InvalidTransitionError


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


class JobState(str, Enum):
    QUEUED = "queued"
    LEASED = "leased"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    DEAD = "dead"
    CANCELLED = "cancelled"


class RunState(str, Enum):
    QUEUED = "queued"
    LEASED = "leased"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    TIMED_OUT = "timed_out"
    CANCELLED = "cancelled"
    LOST = "lost"


class WorkerState(str, Enum):
    IDLE = "idle"
    BUSY = "busy"
    DRAINING = "draining"
    DEAD = "dead"


# Maps each state to the set of states it may transition into.
# Terminal states map to empty sets.

_TASK_TRANSITIONS: dict[TaskState, frozenset[TaskState]] = {
    TaskState.PROPOSED:   frozenset({TaskState.READY, TaskState.CANCELLED}),
    TaskState.READY:      frozenset({TaskState.RUNNING, TaskState.CANCELLED}),
    TaskState.RUNNING:    frozenset({TaskState.IN_REVIEW, TaskState.BLOCKED,
                                     TaskState.FAILED, TaskState.CANCELLED}),
    TaskState.IN_REVIEW:  frozenset({TaskState.ACCEPTED, TaskState.REVISION,
                                     TaskState.FAILED}),
    TaskState.ACCEPTED:   frozenset(),
    TaskState.BLOCKED:    frozenset({TaskState.READY, TaskState.CANCELLED}),
    # revision returns to ready; at-most-two-rounds is enforced by application layer
    TaskState.REVISION:   frozenset({TaskState.READY, TaskState.CANCELLED}),
    TaskState.FAILED:     frozenset(),
    TaskState.CANCELLED:  frozenset(),
}

_JOB_TRANSITIONS: dict[JobState, frozenset[JobState]] = {
    JobState.QUEUED:     frozenset({JobState.LEASED, JobState.CANCELLED}),
    # recovery can re-queue a leased job or mark it dead
    JobState.LEASED:     frozenset({JobState.RUNNING, JobState.QUEUED,
                                    JobState.DEAD, JobState.CANCELLED}),
    # a running job whose lease expires (or that fails transiently) is re-queued
    JobState.RUNNING:    frozenset({JobState.SUCCEEDED, JobState.FAILED,
                                    JobState.QUEUED, JobState.DEAD,
                                    JobState.CANCELLED}),
    JobState.SUCCEEDED:  frozenset(),
    JobState.FAILED:     frozenset(),
    JobState.DEAD:       frozenset(),
    JobState.CANCELLED:  frozenset(),
}

_RUN_TRANSITIONS: dict[RunState, frozenset[RunState]] = {
    RunState.QUEUED:     frozenset({RunState.LEASED}),
    # first heartbeat transitions leased → running; recovery marks leased → lost
    RunState.LEASED:     frozenset({RunState.RUNNING, RunState.LOST}),
    # recovery marks a running run lost when its lease expires
    RunState.RUNNING:    frozenset({RunState.SUCCEEDED, RunState.FAILED,
                                    RunState.TIMED_OUT, RunState.CANCELLED,
                                    RunState.LOST}),
    RunState.SUCCEEDED:  frozenset(),
    RunState.FAILED:     frozenset(),
    RunState.TIMED_OUT:  frozenset(),
    RunState.CANCELLED:  frozenset(),
    RunState.LOST:       frozenset(),
}

_WORKER_TRANSITIONS: dict[WorkerState, frozenset[WorkerState]] = {
    WorkerState.IDLE:     frozenset({WorkerState.BUSY, WorkerState.DRAINING,
                                     WorkerState.DEAD}),
    WorkerState.BUSY:     frozenset({WorkerState.IDLE, WorkerState.DRAINING,
                                     WorkerState.DEAD}),
    WorkerState.DRAINING: frozenset({WorkerState.DEAD}),
    WorkerState.DEAD:     frozenset(),
}

_MAPS = {
    "Task":   _TASK_TRANSITIONS,
    "Job":    _JOB_TRANSITIONS,
    "Run":    _RUN_TRANSITIONS,
    "Worker": _WORKER_TRANSITIONS,
}


def _transition(entity: str, transitions: dict, current, requested):
    allowed = transitions.get(current, frozenset())
    if requested not in allowed:
        raise InvalidTransitionError(entity, current.value, requested.value)
    return requested


def task_transition(current: TaskState, requested: TaskState) -> TaskState:
    return _transition("Task", _TASK_TRANSITIONS, current, requested)


def job_transition(current: JobState, requested: JobState) -> JobState:
    return _transition("Job", _JOB_TRANSITIONS, current, requested)


def run_transition(current: RunState, requested: RunState) -> RunState:
    return _transition("Run", _RUN_TRANSITIONS, current, requested)


def worker_transition(current: WorkerState, requested: WorkerState) -> WorkerState:
    return _transition("Worker", _WORKER_TRANSITIONS, current, requested)


def is_terminal(state: TaskState | JobState | RunState | WorkerState) -> bool:
    """Return True if the state has no outgoing transitions."""
    entity_name = {
        TaskState: "Task",
        JobState: "Job",
        RunState: "Run",
        WorkerState: "Worker",
    }[type(state)]
    return not bool(_MAPS[entity_name].get(state, frozenset()))
