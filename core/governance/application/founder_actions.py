"""Founder-only governance actions. Every caller must already have verified
the founder: a live session, plus a passkey step-up bound to this exact action
for approve, budget cap and resume (api-spec §2, §3.3, §3.6). These use cases
enforce the governance rules and write the audit trail; they do not check
identity themselves."""

import uuid
from datetime import datetime, timezone
from decimal import Decimal

from core.contracts.governance import BudgetScope, EmergencyLevel
from core.governance.application.ports import (
    ApprovalStorePort,
    AuditLogPort,
    BudgetWriterPort,
    EmergencyControlPort,
)
from core.governance.domain.entities import ApprovalRequest, Budget, EmergencyState
from core.governance.domain.enums import ApprovalStatus

FOUNDER_ACTOR = "founder"


class FounderActionError(Exception):
    """The action is not permitted in the current state."""


class DecideApproval:
    def __init__(self, store: ApprovalStorePort, audit: AuditLogPort) -> None:
        self._store = store
        self._audit = audit

    def pending(self, request_id: uuid.UUID) -> ApprovalRequest:
        """The request, if it can still be decided."""
        request = self._store.get_by_id(request_id)
        if request is None:
            raise FounderActionError(f"approval {request_id} does not exist")
        if request.status is not ApprovalStatus.PENDING:
            raise FounderActionError(f"approval {request_id} is {request.status.value}")
        if request.expiry <= datetime.now(timezone.utc):
            raise FounderActionError(f"approval {request_id} expired at {request.expiry}")
        return request

    def approve(self, request_id: uuid.UUID, payload_hash: str, assertion_reference: str) -> None:
        """payload_hash is the hash the founder's passkey assertion was bound to;
        a request whose payload changed since then is not approved."""
        request = self.pending(request_id)
        if request.payload_hash != payload_hash:
            raise FounderActionError("the approval payload changed; a new approval is required")
        if not self._store.approve(request_id, assertion_reference, datetime.now(timezone.utc)):
            raise FounderActionError(f"approval {request_id} is no longer pending")
        self._audit.append("approval.approved", FOUNDER_ACTOR, f"approval:{request_id}")

    def reject(self, request_id: uuid.UUID) -> None:
        self.pending(request_id)
        self._store.reject(request_id)
        self._audit.append("approval.rejected", FOUNDER_ACTOR, f"approval:{request_id}")


class SetBudgetCap:
    def __init__(self, budgets: BudgetWriterPort, audit: AuditLogPort) -> None:
        self._budgets = budgets
        self._audit = audit

    def execute(self, scope: BudgetScope, scope_id: str, cap: Decimal) -> Budget:
        if cap < 0:
            raise FounderActionError("a budget cap cannot be negative")
        if not scope_id:
            raise FounderActionError("a budget cap needs a scope id")
        budget = self._budgets.set(scope, scope_id, cap, FOUNDER_ACTOR)
        self._audit.append(
            "budget.cap_set", FOUNDER_ACTOR, f"budget:{scope.value}:{scope_id}:{cap}"
        )
        return budget


class EmergencyControl:
    def __init__(self, store: EmergencyControlPort, audit: AuditLogPort) -> None:
        self._store = store
        self._audit = audit

    def stop(self, level: EmergencyLevel, scope: str, reason: str) -> EmergencyState:
        """Needs no step-up (business-rules §9.4): stopping must be one step."""
        state = self._store.activate(level, scope or "company", FOUNDER_ACTOR, reason or "founder stop")
        self._audit.append("emergency.activated", FOUNDER_ACTOR, f"emergency:{level.value}:{state.scope}")
        return state

    def resume(self) -> None:
        if self._store.current() is None:
            raise FounderActionError("no emergency stop is active")
        self._store.deactivate(FOUNDER_ACTOR)
        self._audit.append("emergency.cleared", FOUNDER_ACTOR, "emergency")
