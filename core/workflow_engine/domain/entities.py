import uuid
from dataclasses import dataclass
from enum import StrEnum
from datetime import datetime
from decimal import Decimal

from core.contracts.records import EvidenceKind, RecordKind, RecordStatus
from core.workflow_engine.domain.states import TaskState


class TaskKind(StrEnum):
    # Department work, done by a specialist and reviewed by its manager.
    WORK = "work"
    # The Orchestrator's own analysis of a specification into a plan; its
    # review is the founder's plan approval.
    ANALYSIS = "analysis"
    # A one-off founder question to the Orchestrator; the founder reviews it.
    QUESTION = "question"


@dataclass(frozen=True)
class Task:
    id: uuid.UUID
    department: str
    state: TaskState
    acceptance_criteria: str
    # Completed revision rounds; at most two (business-rules §6.1).
    revision_round: int = 0
    # The agent responsible for the task; None until it is assigned.
    owner_agent_id: uuid.UUID | None = None
    project_id: uuid.UUID | None = None
    # FK to task.id — nullable; supports subtask nesting up to depth 3.
    parent_task_id: uuid.UUID | None = None
    deadline: datetime | None = None
    budget_envelope: Decimal | None = None
    title: str = ""
    kind: TaskKind = TaskKind.WORK
    # Versions the job key when a blocked task is released (migration 0037).
    dispatch_seq: int = 0
    plan_id: uuid.UUID | None = None


@dataclass(frozen=True)
class TaskRequirement:
    """One row in the task_requirement many-to-many join table.

    requirement_id references a future requirement table; the FK constraint
    is deferred until that schema exists (see migration 0014).
    """

    task_id: uuid.UUID
    requirement_id: uuid.UUID


@dataclass(frozen=True)
class Record:
    """Append-only. status is final when the row is written."""

    id: uuid.UUID
    task_id: uuid.UUID
    kind: RecordKind
    payload: dict
    sender: str
    status: RecordStatus
    receiver: str | None = None
    run_id: uuid.UUID | None = None


@dataclass(frozen=True)
class Evidence:
    """Immutable."""

    id: uuid.UUID
    task_id: uuid.UUID
    kind: EvidenceKind
    source: str
    reference: str
    hash: str
    exit_code: int | None = None
