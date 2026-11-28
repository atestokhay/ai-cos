"""The tools that exist. In this group: one read-only tool, no external effect."""

from core.contracts.governance import PermissionLevel
from core.tool_registry.domain.tools import ToolDefinition, ToolRegistry

READ_TASK_HISTORY = "read_task_history"

DEFAULT_HISTORY_LIMIT = 20
MAX_HISTORY_LIMIT = 50

# No task argument on purpose: the task is the one the calling run belongs to.
read_task_history = ToolDefinition(
    name=READ_TASK_HISTORY,
    description=(
        "Read the records and evidence already written for the task you are "
        "working on, newest first."
    ),
    parameters={
        "type": "object",
        "properties": {
            "limit": {
                "type": "integer",
                "minimum": 1,
                "maximum": MAX_HISTORY_LIMIT,
                "description": "Maximum number of records and of evidence rows.",
            }
        },
        "additionalProperties": False,
    },
    permission_level=PermissionLevel.L0,
)

BUILTIN_TOOLS = ToolRegistry.of([read_task_history])
