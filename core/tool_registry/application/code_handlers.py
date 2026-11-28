"""Handlers of the code tools. See core/tool_registry/domain/code_tools.py:
not registered anywhere outside the test suite."""

import uuid
from dataclasses import dataclass
from typing import Any, Protocol

from core.contracts.runner import RunRequest, RunResult, SandboxLimits
from core.tool_registry.domain.tools import ToolArgumentError, ToolContext


class TaskWorkspacePort(Protocol):
    """Text files of one task. Durable storage belongs to the project
    workspace volume on the Runner host (§4.2) and is not built yet."""

    def write(self, task_id: uuid.UUID, path: str, content: str) -> None: ...
    def read(self, task_id: uuid.UUID, path: str) -> str | None: ...
    def files(self, task_id: uuid.UUID) -> dict[str, str]: ...


class RunnerPort(Protocol):
    def run(self, request: RunRequest) -> RunResult: ...


@dataclass(frozen=True)
class TestProfile:
    image: str
    command: tuple[str, ...]
    limits: SandboxLimits = SandboxLimits()


OUTPUT_TO_MODEL = 8_000  # characters of stdout/stderr returned to the model


class WriteFile:
    def __init__(self, workspace: TaskWorkspacePort) -> None:
        self._workspace = workspace

    def __call__(self, context: ToolContext, arguments: dict[str, Any]) -> dict[str, Any]:
        self._workspace.write(context.task_id, arguments["path"], arguments["content"])
        return {"written": arguments["path"], "bytes": len(arguments["content"].encode())}


class ReadFile:
    def __init__(self, workspace: TaskWorkspacePort) -> None:
        self._workspace = workspace

    def __call__(self, context: ToolContext, arguments: dict[str, Any]) -> dict[str, Any]:
        content = self._workspace.read(context.task_id, arguments["path"])
        if content is None:
            return {"error": "not_found", "path": arguments["path"]}
        return {"path": arguments["path"], "content": content}


class RunTests:
    """Sends the task's workspace to the Runner with a fixed profile. The
    result is untrusted output of unreviewed code: returned as data."""

    def __init__(self, workspace: TaskWorkspacePort, runner: RunnerPort,
                 profiles: dict[str, TestProfile]) -> None:
        self._workspace = workspace
        self._runner = runner
        self._profiles = dict(profiles)

    def __call__(self, context: ToolContext, arguments: dict[str, Any]) -> dict[str, Any]:
        profile = self._profiles.get(arguments["profile"])
        if profile is None:
            raise ToolArgumentError(f"unknown test profile '{arguments['profile']}'")
        result = self._runner.run(RunRequest(
            request_id=uuid.uuid4(), image=profile.image, command=list(profile.command),
            files=self._workspace.files(context.task_id), limits=profile.limits,
        ))
        return {
            "request_id": str(result.request_id),
            "exit_code": result.exit_code,
            "timed_out": result.timed_out,
            "passed": result.exit_code == 0 and not result.timed_out,
            "stdout": result.stdout[-OUTPUT_TO_MODEL:],
            "stderr": result.stderr[-OUTPUT_TO_MODEL:],
        }
