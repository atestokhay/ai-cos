"""Typed tool definitions, argument validation and the effective tool list.

A definition says what a tool is and what its arguments look like. It grants
nothing: whether a tool may run is decided by governance policy.
"""

import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

import jsonschema
import jsonschema.exceptions

from core.contracts.governance import PermissionLevel


class UnknownToolError(Exception):
    def __init__(self, name: str) -> None:
        super().__init__(f"tool '{name}' is not registered")
        self.name = name


class ToolArgumentError(Exception):
    """The arguments do not match the tool's parameter schema."""


@dataclass(frozen=True)
class ToolDefinition:
    name: str
    description: str
    # JSON Schema of the arguments object.
    parameters: Mapping[str, Any]
    # The level the tool needs. Policy must grant the tool for it to run.
    permission_level: PermissionLevel

    def validate_arguments(self, arguments: Mapping[str, Any]) -> None:
        try:
            jsonschema.validate(instance=dict(arguments), schema=dict(self.parameters))
        except jsonschema.exceptions.ValidationError as exc:
            raise ToolArgumentError(
                f"arguments for tool '{self.name}' are invalid: {exc.message}"
            ) from exc


@dataclass(frozen=True)
class ToolContext:
    """Where a tool call comes from. Resolved by the gateway, not by the model."""

    run_id: uuid.UUID
    task_id: uuid.UUID
    agent_version_id: uuid.UUID


@dataclass(frozen=True)
class RunBinding:
    """What the database says about a live run: its task and the agent version
    pinned on its job."""

    task_id: uuid.UUID
    pinned_agent_version: uuid.UUID | None


@dataclass(frozen=True)
class ToolRegistry:
    definitions: Mapping[str, ToolDefinition] = field(default_factory=dict)

    @classmethod
    def of(cls, definitions: Iterable[ToolDefinition]) -> "ToolRegistry":
        return cls({d.name: d for d in definitions})

    def get(self, name: str) -> ToolDefinition:
        definition = self.definitions.get(name)
        if definition is None:
            raise UnknownToolError(name)
        return definition

    def names(self) -> frozenset[str]:
        return frozenset(self.definitions)


def effective_tools(requested: Iterable[str], granted: Iterable[str]) -> frozenset[str]:
    """Effective tool list = tools requested by the agent definition ∩ tools
    granted by policy (business-rules §9.1). A definition cannot give itself a
    tool, and a grant gives nothing to a definition that did not ask."""
    return frozenset(requested) & frozenset(granted)
