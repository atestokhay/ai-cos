"""Cross-boundary DTOs for tool calls made through the gateway."""

import uuid
from typing import Any

from pydantic import BaseModel, Field

from core.contracts.model_router import ToolDefinition


class EffectiveToolsRequest(BaseModel):
    model_config = {"frozen": True}

    agent_version_id: uuid.UUID


class EffectiveToolsResponse(BaseModel):
    """Tools the agent version may use: requested by the definition ∩ granted
    by policy (business-rules §9.1)."""

    model_config = {"frozen": True}

    tools: list[ToolDefinition] = Field(default_factory=list)


class ToolCallRequest(BaseModel):
    """A tool call on behalf of a run.

    None of these fields comes from the model: the worker fills them from its
    own claim. The gateway does not take them on trust either. It accepts the
    call only if run_id is the live run of a job currently leased by worker_id
    and pinned to agent_version_id, and it derives the task from that job. The
    task a tool acts on is never an argument.
    """

    model_config = {"frozen": True}

    agent_version_id: uuid.UUID
    run_id: uuid.UUID
    worker_id: uuid.UUID
    tool: str
    arguments: dict[str, Any] = Field(default_factory=dict)


class ToolCallResponse(BaseModel):
    model_config = {"frozen": True}

    tool: str
    result: dict[str, Any]
