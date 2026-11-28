"""Memory entries (data-model §7, business-rules §13)."""

import uuid
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum


class MemoryKind(StrEnum):
    COMPANY_POLICY = "company_policy"
    DEPARTMENT_KNOWLEDGE = "department_knowledge"
    PROJECT_SPECIFICATION = "project_specification"
    TASK_HISTORY = "task_history"
    AGENT_WORKING_CONTEXT = "agent_working_context"
    LESSON = "lesson"


class MemoryScope(StrEnum):
    COMPANY = "company"
    DEPARTMENT = "department"
    PROJECT = "project"


class MemoryStatus(StrEnum):
    DRAFT = "draft"
    PROPOSED = "proposed"
    APPROVED = "approved"
    REJECTED = "rejected"
    SUPERSEDED = "superseded"
    EXPIRED = "expired"
    UNREVIEWED = "unreviewed"


class DataClass(StrEnum):
    PUBLIC = "public"
    PROJECT_CONFIDENTIAL = "project-confidential"
    RESTRICTED = "restricted"


@dataclass(frozen=True)
class MemoryEntry:
    id: uuid.UUID
    kind: MemoryKind
    scope: MemoryScope
    scope_id: str | None
    content: str
    source: str
    author: str
    status: MemoryStatus
    data_class: DataClass = DataClass.PROJECT_CONFIDENTIAL
    reviewer: str | None = None
    supersedes: uuid.UUID | None = None
    created_at: datetime | None = None


@dataclass(frozen=True)
class RetrievalScope:
    """Who is asking: the agent, its department and the task's project."""

    agent_id: str
    department: str
    project_id: str | None
