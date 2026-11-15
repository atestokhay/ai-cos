from collections.abc import Callable

from core.contracts.task_queue import StepResult
from core.foundation.ids import new_uuid7
from core.task_queue.application.ports import StepStorePort
from core.task_queue.domain.entities import Step
from core.task_queue.domain.lease import LeaseOwnership
from core.task_queue.domain.steps import StepOutcome


class ExecuteStep:
    """Run one step at most once per job.

    If an earlier run of the same job already committed a step with this
    sequence and request hash, its stored result is returned and `run` is
    not called. Otherwise `run` is called and its outcome is appended under
    the fencing guards; a lost lease raises LeaseLostError and stores nothing.
    """

    def __init__(self, steps: StepStorePort) -> None:
        self._steps = steps

    def execute(
        self,
        ownership: LeaseOwnership,
        sequence: int,
        kind: str,
        request_hash: str,
        run: Callable[[], StepOutcome],
    ) -> StepResult:
        prior = self._steps.find_prior(ownership.job_id, sequence, request_hash)
        if prior is not None:
            return StepResult(
                run_id=prior.run_id,
                step_id=prior.id,
                sequence=sequence,
                result=prior.result,
                reused=True,
            )

        outcome = run()
        step = Step(
            id=new_uuid7(),
            run_id=ownership.run_id,
            sequence=sequence,
            kind=kind,
            request_hash=request_hash,
            redacted_result_ref=outcome.redacted_result_ref,
            usage=outcome.usage,
            result=outcome.result,
        )
        self._steps.append(ownership, step)
        return StepResult(
            run_id=step.run_id,
            step_id=step.id,
            sequence=sequence,
            result=step.result,
            reused=False,
        )
