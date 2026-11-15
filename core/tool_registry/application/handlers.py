"""Handlers of the built-in tools."""

from typing import Any

from core.tool_registry.application.ports import TaskHistoryReaderPort
from core.tool_registry.domain.builtin import DEFAULT_HISTORY_LIMIT
from core.tool_registry.domain.tools import ToolContext


class ReadTaskHistory:
    """Read-only. Reads only the task in the context, which the gateway derived
    from the calling run."""

    def __init__(self, reader: TaskHistoryReaderPort) -> None:
        self._reader = reader

    def __call__(self, context: ToolContext, arguments: dict[str, Any]) -> dict[str, Any]:
        limit = arguments.get("limit", DEFAULT_HISTORY_LIMIT)
        return self._reader.read(context.task_id, limit)
