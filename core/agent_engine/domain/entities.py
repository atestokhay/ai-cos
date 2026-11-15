import uuid
from dataclasses import dataclass
from enum import StrEnum


class AgentVersionStatus(StrEnum):
    DRAFT = "draft"
    ACTIVE = "active"
    RETIRED = "retired"


class AgentTier(StrEnum):
    """Model capability tier (architecture §5). A class of capability, not a model."""

    FAST = "fast"
    REASON = "reason"
    DEEP = "deep"


@dataclass(frozen=True)
class Agent:
    # Stable identity.
    id: uuid.UUID
    role: str
    # Plain text: the Department table and manager relationship do not exist yet.
    department: str
    manager: str | None = None


@dataclass(frozen=True)
class AgentVersion:
    """An agent definition. It describes behaviour and what it asks for; its
    actual authority comes from governance policy (data-model §2)."""

    id: uuid.UUID
    agent_id: uuid.UUID
    instructions: str
    requested_tools: frozenset[str]
    tier: AgentTier
    status: AgentVersionStatus
    playbook_references: tuple[str, ...] = ()
    # Placeholder until the Evaluation Engine exists.
    golden_task_result: dict | None = None
