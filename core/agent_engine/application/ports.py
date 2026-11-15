import uuid
from collections.abc import Callable
from typing import Any, Protocol

from core.agent_engine.domain.entities import Agent, AgentVersion
from core.contracts.model_router import ModelCallRequest, ModelCallResponse, ToolDefinition
from core.contracts.task_queue import StepResult
from core.task_queue.domain.steps import StepOutcome


class AgentStorePort(Protocol):
    def get_agent(self, agent_id: uuid.UUID) -> Agent | None: ...
    def get_version(self, version_id: uuid.UUID) -> AgentVersion | None: ...
    def active_version_for(self, agent_id: uuid.UUID) -> uuid.UUID | None: ...


class GatewayPort(Protocol):
    """The only way the Agent Engine reaches a model or a tool. Every call is
    admitted by governance inside the gateway.

    Raises GatewayDeniedError when the gateway refuses a call, and
    TransientExecutionError when it is unavailable.
    """

    def effective_tools(self, agent_version_id: uuid.UUID) -> list[ToolDefinition]: ...

    def call_model(self, request: ModelCallRequest) -> ModelCallResponse: ...

    def call_tool(
        self,
        agent_version_id: uuid.UUID,
        run_id: uuid.UUID,
        worker_id: uuid.UUID,
        tool: str,
        arguments: dict[str, Any],
    ) -> dict[str, Any]: ...


# Runs one step at most once per job: (sequence, kind, request_hash, run).
StepRunner = Callable[[int, str, str, Callable[[], StepOutcome]], StepResult]
