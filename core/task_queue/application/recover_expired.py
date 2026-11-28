from datetime import datetime

from core.task_queue.application.ports import RecoveryPort


class RecoverExpired:
    """Take back jobs whose lease expired so another worker can claim them."""

    def __init__(self, recovery: RecoveryPort) -> None:
        self._recovery = recovery

    def execute(self, now: datetime | None = None) -> int:
        return self._recovery.recover_expired(now)
