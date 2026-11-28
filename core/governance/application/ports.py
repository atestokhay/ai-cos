"""Abstract ports (Protocol interfaces) for the governance application layer."""

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Protocol

from core.contracts.governance import (
    ActionContext,
    BudgetCheckRequest,
    BudgetScope,
    BudgetVerdict,
    PermissionLevel,
    GovernanceVerdict,
    EmergencyLevel,
    EmergencyStateDTO,
)
from core.governance.domain.entities import (
    ApprovalRequest,
    AuditEntry,
    Budget,
    EmergencyState,
    PolicyVersion,
    Verdict,
)
from core.governance.domain.policy import Policy


class ApprovalStorePort(Protocol):
    def create_request(self, request: ApprovalRequest) -> None: ...
    def get_by_id(self, request_id: uuid.UUID) -> ApprovalRequest | None: ...
    def consume(self, request_id: uuid.UUID, consumed_time: datetime) -> None: ...
    def reject(self, request_id: uuid.UUID) -> None: ...
    def expire_before(self, cutoff: datetime) -> int: ...
    def approve(self, request_id: uuid.UUID, assertion_reference: str, now: datetime) -> bool: ...
    def list_requests(
        self, statuses: list[str] | None = None, limit: int = 100
    ) -> list[ApprovalRequest]: ...


class ApprovalNotifierPort(Protocol):
    def approval_requested(self, request: ApprovalRequest) -> None:
        """Called once the request is stored. Must not raise."""
        ...


class VerdictStorePort(Protocol):
    def write(self, verdict: Verdict) -> None: ...


class PolicyPort(Protocol):
    def active_version(self) -> PolicyVersion: ...
    def load_policy(self) -> Policy: ...


class EmergencyStatePort(Protocol):
    def current(self) -> EmergencyState | None: ...


class BudgetPort(Protocol):
    def get(self, scope: BudgetScope, scope_id: str) -> Budget | None: ...


class BudgetWriterPort(Protocol):
    def set(self, scope: BudgetScope, scope_id: str, cap: Decimal, set_by: str) -> Budget: ...
    def list(self) -> list[Budget]: ...


class EmergencyControlPort(Protocol):
    def current(self) -> EmergencyState | None: ...
    def activate(self, level: EmergencyLevel, scope: str, who: str, reason: str) -> EmergencyState: ...
    def deactivate(self, cleared_by: str) -> None: ...


class SpendPort(Protocol):
    def spent(
        self, scope: BudgetScope, scope_id: str, now: datetime
    ) -> Decimal | None:
        """Cost already recorded for the scope; day and month use the period
        containing now. None means spend cannot be attributed to this scope."""
        ...


class AuditLogPort(Protocol):
    def append(self, event: str, actor: str, subject: str) -> AuditEntry: ...
    def append_once(self, event: str, actor: str, subject: str) -> bool:
        """Append unless a row with this event and subject exists. True if appended."""
        ...


class BudgetAlertPort(Protocol):
    def notify_founder(
        self, scope: BudgetScope, scope_id: str, threshold: int, subject: str
    ) -> None: ...


class GovernancePort(Protocol):
    def admit(self, ctx: ActionContext) -> GovernanceVerdict: ...
    def emergency_state(self) -> EmergencyStateDTO | None: ...
    def check_budget(self, request: BudgetCheckRequest) -> BudgetVerdict: ...
    def granted_tools(self) -> dict[str, PermissionLevel]:
        """Tools the active policy grants, with the level each is granted at."""
        ...
