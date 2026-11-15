"""Tool dispatch. The only place a tool handler is ever called."""

import logging
import uuid
from collections.abc import Mapping
from typing import Protocol

from apps.gateway.adapters.base import GovernanceDeniedError
from apps.gateway.execution.admission import admit_action
from core.agent_engine.domain.entities import AgentVersion
from core.contracts.governance import ActionContext, PermissionLevel
from core.contracts.model_router import ToolDefinition as ToolDefinitionDTO
from core.contracts.tools import ToolCallRequest, ToolCallResponse
from core.governance.application.ports import GovernancePort
from core.tool_registry.application.ports import LiveRunResolverPort, ToolHandler
from core.tool_registry.domain.tools import (
    ToolContext,
    ToolRegistry,
    UnknownToolError,
    effective_tools,
)

_log = logging.getLogger(__name__)


class AgentVersionReader(Protocol):
    def get_version(self, version_id: uuid.UUID) -> AgentVersion | None: ...


class ToolDispatcher:
    """Order: EmergencyState → Policy → Approval → requested by the agent
    definition → argument schema → lease binding → handler.

    Nothing in the call is taken on trust. The agent version is loaded from the
    database. The run must be the live run of a job leased right now by the
    calling worker and pinned to that same version; the task is read from that
    job. A run id that is unknown, finished, lost, expired, or held by another
    worker is refused, as is a version other than the pinned one.
    """

    def __init__(
        self,
        *,
        governance: GovernancePort,
        registry: ToolRegistry,
        handlers: Mapping[str, ToolHandler],
        agent_versions: AgentVersionReader,
        live_runs: LiveRunResolverPort,
    ) -> None:
        if governance is None:
            raise ValueError("ToolDispatcher requires a GovernancePort")
        missing = registry.names() - set(handlers)
        if missing:
            raise ValueError(f"no handler for registered tools: {sorted(missing)}")
        self._governance = governance
        self._registry = registry
        self._handlers = dict(handlers)
        self._agent_versions = agent_versions
        self._live_runs = live_runs

    def _version(self, version_id: uuid.UUID) -> AgentVersion:
        version = self._agent_versions.get_version(version_id)
        if version is None:
            raise GovernanceDeniedError(f"agent version {version_id} does not exist")
        return version

    def effective_tools(self, agent_version_id: uuid.UUID) -> list[ToolDefinitionDTO]:
        """requested by the definition ∩ granted by policy, limited to tools
        that exist. Sorted by name."""
        version = self._version(agent_version_id)
        granted = self._governance.granted_tools()
        names = effective_tools(version.requested_tools, granted) & self._registry.names()
        return [
            ToolDefinitionDTO(
                name=definition.name,
                description=definition.description,
                parameters=dict(definition.parameters),
            )
            for definition in (self._registry.get(name) for name in sorted(names))
        ]

    def execute_tool(self, call: ToolCallRequest) -> ToolCallResponse:
        version = self._version(call.agent_version_id)
        try:
            definition = self._registry.get(call.tool)
            level = definition.permission_level
        except UnknownToolError:
            definition = None
            # Stated level is irrelevant: policy does not know the tool, so the
            # verdict below is L4/deny. The attempt is still recorded.
            level = PermissionLevel.L4

        # 1–3. Emergency state, policy, approval. An unknown tool is denied here.
        admit_action(
            self._governance,
            ActionContext(
                tool=call.tool,
                arguments=call.arguments,
                actor_id=str(version.agent_id),
                permission_level=level,
            ),
        )
        if definition is None:
            # Policy grants a tool the registry does not have: nothing to run.
            raise GovernanceDeniedError(f"tool '{call.tool}' is not registered")

        # 4. Policy grants the tool; the agent definition must also request it.
        if call.tool not in version.requested_tools:
            raise GovernanceDeniedError(
                f"tool '{call.tool}' is not requested by agent version {version.id}"
            )

        # 5. Arguments. Raises ToolArgumentError.
        definition.validate_arguments(call.arguments)

        # 6. Lease binding. The task comes from the job this worker is running
        # now; neither the model nor the caller can point the tool elsewhere.
        binding = self._live_runs.resolve(call.run_id, call.worker_id)
        if binding is None:
            raise GovernanceDeniedError(
                f"run {call.run_id} is not a live run leased by worker {call.worker_id}"
            )
        if binding.pinned_agent_version != version.id:
            raise GovernanceDeniedError(
                f"agent version {version.id} is not the version pinned on the job of "
                f"run {call.run_id}"
            )

        # 7. Handler.
        context = ToolContext(
            run_id=call.run_id, task_id=binding.task_id, agent_version_id=version.id
        )
        result = self._handlers[call.tool](context, call.arguments)
        _log.info(
            "tool.executed tool=%s run_id=%s task_id=%s", call.tool, call.run_id, binding.task_id
        )
        return ToolCallResponse(tool=call.tool, result=result)
