import uuid
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any


class ProjectStatus(StrEnum):
    ANALYSIS = "analysis"
    CLARIFICATION = "clarification"
    AWAITING_APPROVAL = "awaiting_approval"
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"
    PAUSED = "paused"
    CANCELLED = "cancelled"


class PlanStatus(StrEnum):
    PROPOSED = "proposed"
    AWAITING_APPROVAL = "awaiting_approval"
    APPROVED = "approved"
    REJECTED = "rejected"
    APPLIED = "applied"
    SUPERSEDED = "superseded"


class CommandType(StrEnum):
    NEW_PROJECT = "new_project"
    AMEND_PROJECT = "amend_project"
    ANSWER_CLARIFICATION = "answer_clarification"
    QUESTION = "question"
    CONTROL = "control"


@dataclass(frozen=True)
class Project:
    id: uuid.UUID
    name: str
    status: ProjectStatus
    spending_cap: Decimal | None = None


@dataclass(frozen=True)
class SpecVersion:
    id: uuid.UUID
    project_id: uuid.UUID
    number: int
    text: str
    hash: str


@dataclass(frozen=True)
class Plan:
    id: uuid.UUID
    project_id: uuid.UUID
    spec_version_id: uuid.UUID
    task_graph: dict[str, Any]
    budget_envelope: Decimal | None
    status: PlanStatus
    approval_id: uuid.UUID | None
    job_id: uuid.UUID | None
    created_at: datetime | None = None


@dataclass(frozen=True)
class Command:
    id: uuid.UUID
    type: CommandType
    project_id: uuid.UUID | None
    payload: dict[str, Any]


# The founder's identity on records it writes (notes, review decisions).
FOUNDER = "founder"
