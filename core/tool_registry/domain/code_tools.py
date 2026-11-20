"""Code tools: write files into the task's workspace and run its tests in the
Runner's sandbox (business-rules §9.2: sandbox test and build are L0).

NOT REGISTERED in BUILTIN_TOOLS and NOT in the baseline policy: nothing in the
running gateway or worker can call them. They are exercised end to end only
inside the test suite until the Runner is deployed on its own host
(architecture §4.2; ADR-0008, overnight G).

There is no free-form command: `run_tests` names a test profile that the
gateway maps to a fixed image and command.
"""

from core.contracts.governance import PermissionLevel
from core.tool_registry.domain.tools import ToolDefinition, ToolRegistry

WRITE_FILE = "write_file"
READ_FILE = "read_file"
RUN_TESTS = "run_tests"

MAX_PATH = 200
MAX_CONTENT = 200_000
_PATH_PATTERN = r"^(?!/)(?!.*(^|/)\.\.?(/|$))(?!.*//)[A-Za-z0-9._/-]{1,200}$"

write_file = ToolDefinition(
    name=WRITE_FILE,
    description="Create or replace a text file in this task's workspace.",
    parameters={
        "type": "object",
        "properties": {
            "path": {"type": "string", "pattern": _PATH_PATTERN, "maxLength": MAX_PATH},
            "content": {"type": "string", "maxLength": MAX_CONTENT},
        },
        "required": ["path", "content"],
        "additionalProperties": False,
    },
    permission_level=PermissionLevel.L0,
)

read_file = ToolDefinition(
    name=READ_FILE,
    description="Read a text file from this task's workspace.",
    parameters={
        "type": "object",
        "properties": {"path": {"type": "string", "pattern": _PATH_PATTERN, "maxLength": MAX_PATH}},
        "required": ["path"],
        "additionalProperties": False,
    },
    permission_level=PermissionLevel.L0,
)

run_tests = ToolDefinition(
    name=RUN_TESTS,
    description=(
        "Run the task workspace's tests in an isolated sandbox (no network) and "
        "return the exit code and output."
    ),
    parameters={
        "type": "object",
        "properties": {"profile": {"type": "string", "pattern": "^[a-z0-9-]{1,40}$"}},
        "required": ["profile"],
        "additionalProperties": False,
    },
    permission_level=PermissionLevel.L0,
)

CODE_TOOLS = ToolRegistry.of([write_file, read_file, run_tests])
