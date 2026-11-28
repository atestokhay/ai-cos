class LeaseLostError(Exception):
    """Raised when a worker-owned conditional UPDATE returns 0 rows.

    Indicates the fencing generation has advanced — another worker or the
    recovery process has taken ownership. The worker must stop immediately
    and write no further results for the affected run.
    """


class EmergencyActiveError(Exception):
    """Raised when emergency_lock.is_active is true during a claim attempt."""


class AttemptLimitReachedError(Exception):
    """Raised when job.attempt_count has reached job.max_attempts."""


class TransientExecutionError(Exception):
    """Raised by a step for a retryable failure (transient provider or server error)."""


class InvalidTransitionError(Exception):
    """Raised when a requested state transition is not permitted."""

    def __init__(self, entity: str, current: str, requested: str) -> None:
        super().__init__(
            f"{entity}: transition from '{current}' to '{requested}' is not allowed"
        )
        self.entity = entity
        self.current = current
        self.requested = requested
