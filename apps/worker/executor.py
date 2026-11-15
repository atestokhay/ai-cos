"""What a claimed job does. This group ships only a simulation.

TODO(agent-engine): the real executor (agent loop, model and tool calls through
the gateway) arrives with the Agent Engine group.
"""

import hashlib
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Protocol

from core.contracts.task_queue import JobClaimResult
from core.task_queue.domain.steps import StepOutcome


@dataclass(frozen=True)
class PlannedStep:
    sequence: int
    kind: str
    request_hash: str
    run: Callable[[], StepOutcome]


class JobExecutor(Protocol):
    def plan(self, claim: JobClaimResult) -> Sequence[PlannedStep]: ...


class StubExecutor:
    """Deterministic simulation: no model, tool or network call is made."""

    def __init__(self, steps: int = 1) -> None:
        self._steps = steps

    def plan(self, claim: JobClaimResult) -> Sequence[PlannedStep]:
        return [self._step(claim, sequence) for sequence in range(self._steps)]

    def _step(self, claim: JobClaimResult, sequence: int) -> PlannedStep:
        request = f"stub:{claim.job_id}:{claim.job_type}:{sequence}"
        request_hash = hashlib.sha256(request.encode()).hexdigest()

        def run() -> StepOutcome:
            return StepOutcome(result={"simulated": True, "sequence": sequence})

        return PlannedStep(
            sequence=sequence, kind="tool_call", request_hash=request_hash, run=run
        )
