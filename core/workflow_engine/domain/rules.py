"""Workflow decisions. Pure; no I/O."""

import uuid
from dataclasses import dataclass

from core.contracts.records import ReviewDecision
from core.task_queue.domain.states import JobState
from core.workflow_engine.domain.exceptions import (
    IndependentReviewError,
    InvalidTransitionError,
    MissingEvidenceError,
    WorkflowError,
)
from core.workflow_engine.domain.entities import TaskKind
from core.workflow_engine.domain.states import TaskState

# business-rules §6.1: revision returns to ready for at most two rounds.
MAX_REVISION_ROUNDS = 2

# Job types. A task's own job does its work; a review job runs its reviewer.
TASK_JOB_TYPE = "task_run"
PLAN_JOB_TYPE = "plan_project"
REVIEW_JOB_TYPE = "task_review"

# Sender of records the runtime writes itself.
RUNTIME_SENDER = "workflow_engine"


def job_idempotency_key(task_id: uuid.UUID, revision_round: int, dispatch_seq: int = 0) -> str:
    """One job per task, revision round and release. The round is part of the
    key: a task sent back for revision needs a new job, which the task id alone
    would deduplicate away. A blocked task released back to ready bumps
    dispatch_seq for the same reason."""
    base = f"task:{task_id}:round:{revision_round}"
    return base if dispatch_seq == 0 else f"{base}:seq:{dispatch_seq}"


def review_idempotency_key(task_id: uuid.UUID, revision_round: int, dispatch_seq: int = 0) -> str:
    return "review:" + job_idempotency_key(task_id, revision_round, dispatch_seq)


def job_type_for(kind: "TaskKind") -> str:
    return PLAN_JOB_TYPE if kind is TaskKind.ANALYSIS else TASK_JOB_TYPE


def task_state_for_job(job_state: JobState) -> TaskState | None:
    """Where a running task goes when its job reaches this state. None while
    the job is still in progress."""
    if job_state is JobState.SUCCEEDED:
        return TaskState.IN_REVIEW
    if job_state in (JobState.FAILED, JobState.DEAD):
        return TaskState.FAILED
    if job_state is JobState.CANCELLED:
        return TaskState.CANCELLED
    return None


@dataclass(frozen=True)
class ReviewOutcome:
    """Either a transition (next_state, revision_round) or a rejection (error)."""

    next_state: TaskState | None = None
    revision_round: int = 0
    escalate: bool = False
    error: WorkflowError | None = None


def decide_review(
    *,
    task_state: TaskState,
    revision_round: int,
    reviewer: str,
    authors: frozenset[str],
    has_evidence: bool,
    decision: ReviewDecision,
) -> ReviewOutcome:
    """Apply a ReviewResult to a task.

    Independent review (business-rules §7 item 12): the reviewer cannot be an
    author. Authors are the senders of the task's Report records; with no
    Report the author is unknown and independence cannot be shown, so the
    review is rejected. `accepted` also requires evidence (§6.1).
    """
    if task_state is not TaskState.IN_REVIEW:
        return ReviewOutcome(
            error=InvalidTransitionError(task_state.value, "accepted or revision")
        )
    if not authors:
        return ReviewOutcome(
            error=IndependentReviewError("no Report exists for the task; author unknown")
        )
    if reviewer in authors:
        return ReviewOutcome(
            error=IndependentReviewError(f"reviewer '{reviewer}' is an author of the task")
        )

    if decision is ReviewDecision.APPROVED:
        if not has_evidence:
            return ReviewOutcome(
                error=MissingEvidenceError("a task cannot be accepted without evidence")
            )
        return ReviewOutcome(next_state=TaskState.ACCEPTED, revision_round=revision_round)

    if revision_round >= MAX_REVISION_ROUNDS:
        # Two rounds are used up: the Manager escalates instead of a third.
        return ReviewOutcome(
            next_state=TaskState.BLOCKED, revision_round=revision_round, escalate=True
        )
    return ReviewOutcome(next_state=TaskState.REVISION, revision_round=revision_round + 1)
