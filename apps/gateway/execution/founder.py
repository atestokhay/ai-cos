"""The founder's governance actions and views, and the worker's approval
requests. The gateway is the only process holding the governance identity, so
these run here.

Founder identity: the caller forwards the founder's own session token; it is
checked against the session table. Approve, budget cap and resume additionally
need a passkey assertion made for exactly that action, verified here — the API
cannot approve anything on its own.
"""

import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Protocol

from apps.gateway.adapters.base import GovernanceDeniedError
from core.contracts.approvals import (
    ApprovalOpenRequest,
    ApprovalState,
    ApprovalView,
    BudgetCapChange,
    BudgetView,
    EmergencyStopRequest,
    EmergencyView,
    StepUpOptions,
)
from core.contracts.governance import ActionContext, BudgetScope, Decision, PermissionLevel
from core.governance.application.consume_approval import ApprovalConsumeError, ConsumeApproval
from core.governance.application.expire_approvals import ExpireApprovals
from core.governance.application.founder_actions import (
    DecideApproval,
    EmergencyControl,
    FounderActionError,
    SetBudgetCap,
)
from core.governance.application.ports import (
    ApprovalNotifierPort,
    ApprovalStorePort,
    BudgetWriterPort,
    EmergencyControlPort,
    GovernancePort,
    PolicyPort,
    SpendPort,
)
from core.governance.application.request_approval import RequestApproval
from core.governance.domain.entities import ApprovalRequest
from core.identity.application.use_cases import Ceremonies, Sessions
from core.identity.domain.challenges import (
    approval_subject,
    budget_subject,
    emergency_resume_subject,
)
from core.identity.domain.entities import SessionScope
from core.identity.domain.exceptions import AuthenticationFailedError

_log = logging.getLogger(__name__)

# Actions whose effect stays inside AI-COS and can be undone (an applied
# plan's tasks can be cancelled). Anything else is shown as irreversible.
_REVERSIBLE_TOOLS = frozenset({"approve_plan"})


class FounderUnauthorizedError(Exception):
    """No live full-scope founder session."""


class GovernanceReader(Protocol):
    def audit_entries(self, limit: int = 100, query: str | None = None) -> list[dict]: ...
    def verify_audit_chain(self) -> dict: ...
    def verdicts(self, limit: int = 100) -> list[dict]: ...
    def emergency_history(self, limit: int = 20) -> list[dict]: ...


class ProviderStatus(Protocol):
    def provider_status(self) -> list[dict[str, str]]: ...


@dataclass
class FounderGovernance:
    governance: GovernancePort
    approvals: ApprovalStorePort
    budgets: BudgetWriterPort
    spend: SpendPort
    emergency: EmergencyControlPort
    policy: PolicyPort
    reader: GovernanceReader
    sessions: Sessions
    ceremonies: Ceremonies
    decide: DecideApproval
    set_budget: SetBudgetCap
    emergency_control: EmergencyControl
    providers: ProviderStatus
    approval_notifier: ApprovalNotifierPort | None = None

    # -- identity -----------------------------------------------------------
    def require_founder(self, session_token: str | None) -> None:
        session = self.sessions.authenticate(session_token)
        if session is None or session.scope is not SessionScope.FULL:
            raise FounderUnauthorizedError("a founder session is required")

    def _verify(self, subject: str, challenge_id: uuid.UUID, credential: dict[str, Any]) -> str:
        try:
            passkey = self.ceremonies.verify_step_up(challenge_id, subject, credential)
        except AuthenticationFailedError as exc:
            raise FounderActionError(f"passkey verification failed: {exc}") from exc
        return f"passkey:{passkey.id}:challenge:{challenge_id}"

    def _step_up(self, subject: str) -> StepUpOptions:
        challenge_id, options = self.ceremonies.begin_step_up(subject)
        return StepUpOptions(challenge_id=challenge_id, options=options)

    # -- approvals ----------------------------------------------------------
    @staticmethod
    def _view(request: ApprovalRequest) -> ApprovalView:
        return ApprovalView(
            id=request.id,
            status=request.status.value,
            tool=request.tool,
            requested_by=request.requested_by,
            risk_summary=request.risk_summary,
            payload=request.payload,
            payload_hash=request.payload_hash,
            expiry=request.expiry,
            created_at=request.created_at,
            reversible=request.tool in _REVERSIBLE_TOOLS,
            decided_with_passkey=request.passkey_assertion_reference is not None,
        )

    def list_approvals(self, statuses: list[str] | None, limit: int) -> list[ApprovalView]:
        ExpireApprovals(self.approvals).execute()
        return [self._view(r) for r in self.approvals.list_requests(statuses, limit)]

    def get_approval(self, approval_id: uuid.UUID) -> ApprovalView | None:
        request = self.approvals.get_by_id(approval_id)
        return None if request is None else self._view(request)

    def approval_step_up(self, approval_id: uuid.UUID) -> StepUpOptions:
        request = self.decide.pending(approval_id)
        return self._step_up(approval_subject(request.id, request.payload_hash))

    def approve(
        self, approval_id: uuid.UUID, challenge_id: uuid.UUID, credential: dict[str, Any]
    ) -> ApprovalView:
        request = self.decide.pending(approval_id)
        # The subject is rebuilt from the stored request: the assertion must
        # have been made for this id and this payload hash.
        reference = self._verify(
            approval_subject(request.id, request.payload_hash), challenge_id, credential
        )
        self.decide.approve(approval_id, request.payload_hash, reference)
        _log.info("founder.approval_approved approval_id=%s", approval_id)
        return self.get_approval(approval_id)

    def reject(self, approval_id: uuid.UUID) -> ApprovalView:
        self.decide.reject(approval_id)
        _log.info("founder.approval_rejected approval_id=%s", approval_id)
        return self.get_approval(approval_id)

    # -- budgets ------------------------------------------------------------
    def list_budgets(self) -> list[BudgetView]:
        now = datetime.now(timezone.utc)
        views = []
        for budget in self.budgets.list():
            spent = self.spend.spent(budget.scope, budget.scope_id, now)
            percent = (
                None if spent is None or budget.cap == 0
                else float(spent / budget.cap * 100)
            )
            views.append(
                BudgetView(scope=budget.scope, scope_id=budget.scope_id, cap=budget.cap,
                           spent=spent, percent=percent, set_by=budget.set_by)
            )
        return views

    def budget_step_up(self, change: BudgetCapChange) -> StepUpOptions:
        return self._step_up(budget_subject(change.scope.value, change.scope_id, change.cap))

    def set_budget_cap(
        self, change: BudgetCapChange, challenge_id: uuid.UUID, credential: dict[str, Any]
    ) -> None:
        self._verify(
            budget_subject(change.scope.value, change.scope_id, change.cap),
            challenge_id,
            credential,
        )
        self.set_budget.execute(change.scope, change.scope_id, Decimal(change.cap))

    # -- emergency ----------------------------------------------------------
    def emergency_view(self) -> EmergencyView:
        state = self.emergency.current()
        return EmergencyView(
            active=state is not None,
            level=None if state is None else state.level,
            scope=None if state is None else state.scope,
            history=self.reader.emergency_history(),
        )

    def stop(self, request: EmergencyStopRequest) -> EmergencyView:
        self.emergency_control.stop(request.level, request.scope, request.reason)
        _log.warning("founder.emergency_stop level=%s", request.level.value)
        return self.emergency_view()

    def resume_step_up(self) -> StepUpOptions:
        if self.emergency.current() is None:
            raise FounderActionError("no emergency stop is active")
        return self._step_up(emergency_resume_subject())

    def resume(self, challenge_id: uuid.UUID, credential: dict[str, Any]) -> EmergencyView:
        self._verify(emergency_resume_subject(), challenge_id, credential)
        self.emergency_control.resume()
        _log.warning("founder.emergency_resumed")
        return self.emergency_view()

    # -- read-only views ----------------------------------------------------
    def policy_view(self) -> dict[str, Any]:
        version = self.policy.active_version()
        return {
            "policy_version_id": str(version.id),
            "git_commit": version.git_commit,
            "activated_at": version.activation_time.isoformat(),
            "tools": {name: level.value for name, level in sorted(
                self.governance.granted_tools().items())},
        }

    # -- worker approval requests ------------------------------------------
    def open_approval(self, body: ApprovalOpenRequest) -> ApprovalState:
        """Open an approval for an L3 action. The policy must classify the
        action as L3; anything else is refused (L0–L2 need no approval, L4 and
        unknown actions are denied)."""
        verdict = self.governance.admit(
            ActionContext(
                tool=body.tool,
                arguments=body.payload,
                actor_id=body.requested_by,
                permission_level=PermissionLevel.L3,
            )
        )
        if verdict.decision is Decision.DENY or not verdict.approval_required:
            raise GovernanceDeniedError(
                f"'{body.tool}' is not an L3 action under the active policy: {verdict.reason}"
            )
        request = RequestApproval(self.approvals, self.approval_notifier).execute(
            ActionContext(
                tool=body.tool,
                arguments=body.payload,
                actor_id=body.requested_by,
                permission_level=PermissionLevel.L3,
            ),
            body.payload,
            verdict.verdict_id,
            expiry_minutes=body.expiry_minutes,
        )
        return self.approval_state(request.id)

    def approval_state(self, approval_id: uuid.UUID) -> ApprovalState | None:
        ExpireApprovals(self.approvals).execute()
        request = self.approvals.get_by_id(approval_id)
        if request is None:
            return None
        return ApprovalState(
            approval_id=request.id,
            status=request.status.value,
            expiry=request.expiry,
            payload_hash=request.payload_hash,
        )

    def consume(self, approval_id: uuid.UUID, payload: dict[str, Any]) -> None:
        """Single-use, payload-bound. Raises ApprovalConsumeError."""
        try:
            ConsumeApproval(self.approvals).execute(approval_id, payload)
        except ValueError as exc:  # lost a concurrent single-use race
            raise ApprovalConsumeError(str(exc)) from exc
        _log.info("approval.consumed approval_id=%s", approval_id)
        request = self.approvals.get_by_id(approval_id)
        if request is not None and request.tool == "approve_plan":
            self._apply_plan_cap(payload)

    def _apply_plan_cap(self, payload: dict[str, Any]) -> None:
        """Brief, plan and spending cap are one L3 decision (business-rules §7
        step 8): the approved budget envelope becomes the project's cap."""
        envelope = payload.get("budget_envelope")
        project_id = payload.get("project_id")
        if envelope is None or not project_id:
            return
        self.set_budget.execute(BudgetScope.PROJECT, str(project_id), Decimal(str(envelope)))


__all__ = ["ApprovalConsumeError", "FounderActionError", "FounderGovernance",
           "FounderUnauthorizedError"]
