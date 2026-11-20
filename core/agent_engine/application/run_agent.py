"""RunAgent: the model/tool loop of one run."""

import hashlib
import json
import logging
import uuid
from typing import Any

from core.agent_engine.application.ports import AgentStorePort, GatewayPort, StepRunner
from core.agent_engine.domain.context import build_context
from core.agent_engine.domain.exceptions import (
    AgentVersionNotFoundError,
    GatewayDeniedError,
    StepLimitExceededError,
)
from core.agent_engine.domain.output import RunMode, allowed_kinds, parse_output
from core.contracts.model_router import ModelCallRequest
from core.contracts.records import EvidenceKind, RecordKind
from core.memory_engine.application.use_cases import RetrieveContext
from core.memory_engine.domain.entities import RetrievalScope
from core.task_queue.domain.steps import StepOutcome
from core.workflow_engine.application.ports import RecordStorePort, TaskStorePort
from core.workflow_engine.application.records import RecordEvidence, SubmitRecord
from core.workflow_engine.domain.exceptions import TaskNotFoundError

_log = logging.getLogger(__name__)

# Maximum steps (model and tool calls) per run — architecture §6.1.
MAX_STEPS_PER_RUN = 30


def _hash(value: Any) -> str:
    canonical = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode()).hexdigest()


def _arguments(raw: Any) -> dict[str, Any] | None:
    """Tool arguments as an object, or None if the model sent something else."""
    if isinstance(raw, dict):
        return raw
    try:
        parsed = json.loads(raw or "{}")
    except (json.JSONDecodeError, TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


class RunAgent:
    """Runs a pinned agent version on a task.

    The engine never executes a tool or calls a model itself: both go through
    the GatewayPort, where governance admits each call. The tools offered to the
    model are the effective tool list computed by the gateway; a call to any
    other tool is still sent to the gateway and denied there, and the denial is
    returned to the model as the tool's result.

    Every model and tool call is a step, so a re-claimed job replays committed
    steps from storage instead of calling again.
    """

    def __init__(
        self,
        agents: AgentStorePort,
        tasks: TaskStorePort,
        records: RecordStorePort,
        gateway: GatewayPort,
        submit_record: SubmitRecord,
        max_steps: int = MAX_STEPS_PER_RUN,
        memory: RetrieveContext | None = None,
        record_evidence: RecordEvidence | None = None,
    ) -> None:
        self._agents = agents
        self._tasks = tasks
        self._records = records
        self._gateway = gateway
        self._submit_record = submit_record
        self._max_steps = max_steps
        self._memory = memory
        self._record_evidence = record_evidence

    def execute(
        self,
        *,
        task_id: uuid.UUID,
        job_id: uuid.UUID,
        run_id: uuid.UUID,
        worker_id: uuid.UUID,
        agent_version_id: uuid.UUID,
        run_step: StepRunner,
        mode: RunMode = RunMode.AUTHORING,
    ) -> RecordKind:
        version = self._agents.get_version(agent_version_id)
        if version is None:
            raise AgentVersionNotFoundError(f"agent version {agent_version_id} does not exist")
        task = self._tasks.get(task_id)
        if task is None:
            raise TaskNotFoundError(task_id)

        # An earlier run of this job may have written its record and then lost
        # its lease before the job was closed. The record changes the task's
        # history, so replaying would rebuild a different context and call the
        # model again; the work is already done, so stop here instead.
        for kind in allowed_kinds(mode):
            if self._records.exists_for_job(job_id, kind):
                _log.info("agent.record_already_written job_id=%s kind=%s", job_id, kind.value)
                return kind

        tools = self._gateway.effective_tools(version.id)
        messages = build_context(
            version,
            task,
            self._records.list_for_task(task_id),
            memory=self._memory_for(version, task),
            mode=mode,
        )

        sequence = 0
        while True:
            if sequence >= self._max_steps:
                raise StepLimitExceededError(
                    f"run {run_id} used its {self._max_steps} steps without a final output"
                )
            request = ModelCallRequest(
                tier=version.tier.value,
                messages=messages,
                tools=tools,
                run_id=run_id,  # attributes the cost to this run's budget scope
            )
            response = self._model_step(run_step, sequence, request)
            sequence += 1

            tool_calls = response.get("tool_calls") or []
            if not tool_calls:
                break

            messages = [
                *messages,
                {
                    "role": "assistant",
                    "content": response.get("content") or "",
                    "tool_calls": tool_calls,
                },
            ]
            for call in tool_calls:
                if sequence >= self._max_steps:
                    raise StepLimitExceededError(
                        f"run {run_id} used its {self._max_steps} steps without a final output"
                    )
                result = self._tool_step(run_step, sequence, version.id, run_id, worker_id, call)
                sequence += 1
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call.get("id", ""),
                        "content": json.dumps(result, sort_keys=True),
                    }
                )

        # Model output is data: it becomes a record only if it validates.
        kind, payload = parse_output(response.get("content") or "", mode)
        deliverable = payload.get("deliverable") if kind is RecordKind.REPORT else None
        if deliverable and self._record_evidence is not None:
            # Written before the record: a crash in between leaves a duplicate
            # evidence row on replay, never a Report without its evidence.
            self._record_evidence.execute(
                task_id,
                EvidenceKind.ARTIFACT,
                source="agent_run",
                reference=f"run:{run_id}",
                content_hash=hashlib.sha256(deliverable.encode()).hexdigest(),
            )
        self._submit_record.execute(
            task_id, kind, payload, sender=str(version.agent_id), run_id=run_id
        )
        return kind

    def _memory_for(self, version, task):
        if self._memory is None:
            return []
        agent = self._agents.get_agent(version.agent_id)
        who = RetrievalScope(
            agent_id=str(version.agent_id),
            department=agent.department if agent else task.department,
            project_id=None if task.project_id is None else str(task.project_id),
        )
        query = f"{task.title} {task.acceptance_criteria}"
        return self._memory.execute(query, who)

    def _model_step(
        self, run_step: StepRunner, sequence: int, request: ModelCallRequest
    ) -> dict[str, Any]:
        def run() -> StepOutcome:
            response = self._gateway.call_model(request)
            return StepOutcome(
                result=response.model_dump(mode="json"),
                usage=response.usage.model_dump(mode="json"),
            )

        request_hash = _hash(request.model_dump(mode="json", exclude={"run_id"}))
        return run_step(sequence, "model_call", request_hash, run).result or {}

    def _tool_step(
        self,
        run_step: StepRunner,
        sequence: int,
        agent_version_id: uuid.UUID,
        run_id: uuid.UUID,
        worker_id: uuid.UUID,
        call: dict[str, Any],
    ) -> dict[str, Any]:
        function = call.get("function") or {}
        name = function.get("name", "")
        arguments = _arguments(function.get("arguments"))

        def run() -> StepOutcome:
            if arguments is None:
                return StepOutcome(
                    result={"error": "invalid_arguments", "detail": "arguments are not a JSON object"}
                )
            try:
                # run_id and worker_id come from this worker's claim, never
                # from the model; the gateway checks them against the lease.
                result = self._gateway.call_tool(
                    agent_version_id, run_id, worker_id, name, arguments
                )
            except GatewayDeniedError as exc:
                # The denial is the tool's result; the model may carry on without it.
                _log.warning("agent.tool_denied tool=%s code=%s", name, exc.code)
                return StepOutcome(result={"error": exc.code, "detail": exc.detail})
            return StepOutcome(result=result)

        request_hash = _hash({"tool": name, "arguments": function.get("arguments")})
        return run_step(sequence, "tool_call", request_hash, run).result or {}
