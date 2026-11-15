import uuid
from typing import Any, Protocol

from core.tool_registry.domain.tools import RunBinding, ToolContext


class TaskHistoryReaderPort(Protocol):
    def read(self, task_id: uuid.UUID, limit: int) -> dict[str, Any]: ...


class LiveRunResolverPort(Protocol):
    def resolve(self, run_id: uuid.UUID, worker_id: uuid.UUID) -> RunBinding | None:
        """The task and pinned agent version of the job the run belongs to, but
        only while that run is the one the given worker is executing under a
        valid lease. None otherwise: unknown run, finished or lost run, another
        worker's run, or an expired lease."""
        ...


class ToolHandler(Protocol):
    def __call__(self, context: ToolContext, arguments: dict[str, Any]) -> dict[str, Any]: ...
