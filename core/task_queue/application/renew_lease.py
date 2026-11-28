from datetime import datetime

from core.task_queue.application.ports import HeartbeatPort
from core.task_queue.domain.lease import LeaseOwnership


class RenewLease:
    """Heartbeat. Raises LeaseLostError when the worker no longer owns the job."""

    def __init__(self, heartbeat: HeartbeatPort) -> None:
        self._heartbeat = heartbeat

    def execute(self, ownership: LeaseOwnership) -> datetime:
        return self._heartbeat.renew(ownership)
