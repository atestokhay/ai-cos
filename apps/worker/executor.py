"""What a claimed job does.

An executor drives its steps through `run_step`, which records each step and
makes it run at most once per job. AgentExecutor runs the pinned agent through
the Agent Engine; StubExecutor is a deterministic simulation kept for tests and
for running the queue without a model provider.
"""

import hashlib
import uuid
from collections.abc import Callable
from typing import Protocol

from core.agent_engine.application.run_agent import RunAgent
from core.agent_engine.domain.exceptions import AgentEngineError
from core.agent_engine.domain.output import RunMode
from core.orchestrator.application.analysis import RunAnalysis
from core.workflow_engine.domain.rules import PLAN_JOB_TYPE, REVIEW_JOB_TYPE, TASK_JOB_TYPE
from core.contracts.task_queue import JobClaimResult, StepResult
from core.task_queue.domain.steps import StepOutcome

# (sequence, kind, request_hash, run) -> the step's result, stored or fresh.
StepRunner = Callable[[int, str, str, Callable[[], StepOutcome]], StepResult]


class JobExecutor(Protocol):
    def run(self, claim: JobClaimResult, run_step: StepRunner) -> None: ...


class StubExecutor:
    """Deterministic simulation: no model, tool or network call is made."""

    def __init__(self, steps: int = 1) -> None:
        self._steps = steps

    def run(self, claim: JobClaimResult, run_step: StepRunner) -> None:
        for sequence in range(self._steps):
            request = f"stub:{claim.job_id}:{claim.job_type}:{sequence}"
            request_hash = hashlib.sha256(request.encode()).hexdigest()
            run_step(
                sequence,
                "tool_call",
                request_hash,
                lambda sequence=sequence: StepOutcome(
                    result={"simulated": True, "sequence": sequence}
                ),
            )


class AgentExecutor:
    """Runs the agent version pinned on the job. Model and tool calls happen in
    the gateway; this process holds no provider credential.

    Job types: task_run (the owner does the task), task_review (the manager
    reviews it) and plan_project (the Orchestrator analyses a specification).
    """

    def __init__(
        self,
        run_agent: RunAgent,
        worker_id: uuid.UUID,
        run_analysis: RunAnalysis | None = None,
    ) -> None:
        self._run_agent = run_agent
        self._run_analysis = run_analysis
        # Identifies this process's leases to the gateway on tool calls.
        self._worker_id = worker_id

    def run(self, claim: JobClaimResult, run_step: StepRunner) -> None:
        if claim.pinned_agent_version is None:
            raise AgentEngineError(f"job {claim.job_id} has no pinned agent version")
        if claim.job_type == PLAN_JOB_TYPE:
            if self._run_analysis is None:
                raise AgentEngineError("this worker cannot run analysis jobs")
            self._run_analysis.execute(
                task_id=claim.task_id,
                job_id=claim.job_id,
                run_id=claim.run_id,
                agent_version_id=claim.pinned_agent_version,
                run_step=run_step,
            )
            return
        if claim.job_type not in (TASK_JOB_TYPE, REVIEW_JOB_TYPE):
            raise AgentEngineError(f"unknown job type '{claim.job_type}'")
        self._run_agent.execute(
            task_id=claim.task_id,
            job_id=claim.job_id,
            run_id=claim.run_id,
            worker_id=self._worker_id,
            agent_version_id=claim.pinned_agent_version,
            run_step=run_step,
            mode=RunMode.REVIEW if claim.job_type == REVIEW_JOB_TYPE else RunMode.AUTHORING,
        )
