"""Queue policy: initial values and retry decisions.

The constants are the starting assumptions from architecture §6.1; they are
expected to be tuned against real usage.
"""

from core.task_queue.domain.states import JobState

LEASE_SECONDS = 60
HEARTBEAT_SECONDS = 15
MAX_ATTEMPTS = 3


def state_after_lease_expiry(attempt_count: int, max_attempts: int) -> JobState:
    """A job whose worker was lost is re-queued until its attempts are used up."""
    return JobState.DEAD if attempt_count >= max_attempts else JobState.QUEUED


def state_after_failure(
    attempt_count: int, max_attempts: int, retryable: bool
) -> JobState:
    """Only transient failures are retried; policy and validation failures are not."""
    if not retryable:
        return JobState.FAILED
    return state_after_lease_expiry(attempt_count, max_attempts)
