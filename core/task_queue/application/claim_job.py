import uuid

from core.contracts.task_queue import JobClaimResult
from core.task_queue.application.ports import JobClaimPort
from core.task_queue.domain.lease import LeaseOwnership


def ownership_of(claim: JobClaimResult, worker_id: uuid.UUID) -> LeaseOwnership:
    return LeaseOwnership(
        job_id=claim.job_id,
        run_id=claim.run_id,
        worker_id=worker_id,
        fencing_generation=claim.fencing_generation,
        lease_expiry=claim.lease_expiry,
    )


class ClaimJob:
    """Claim the next job. The claim is committed before any work starts."""

    def __init__(self, jobs: JobClaimPort) -> None:
        self._jobs = jobs

    def execute(self, worker_id: uuid.UUID) -> JobClaimResult | None:
        return self._jobs.claim(worker_id)
