"""CheckBudget use-case: reserve the worst-case cost of a call against every
budget scope it belongs to, before the provider is called.

KNOWN GAP (ADR-0005): the reservation is not persisted, so the check is not
atomic. Concurrent calls can each read the same spend and together exceed a
cap. TODO: a reservation table written in the same transaction as the check.
"""

import logging
from collections.abc import Callable
from datetime import datetime, timezone

from core.contracts.governance import BudgetCheckRequest, BudgetScope, BudgetVerdict
from core.governance.application.ports import (
    AuditLogPort,
    BudgetAlertPort,
    BudgetPort,
    SpendPort,
)
from core.governance.domain.budget import assess, period_key

_log = logging.getLogger(__name__)

_ACTOR = "governance"
_ALERT_THRESHOLD = 80


def _subject(scope: BudgetScope, scope_id: str, now: datetime) -> str:
    """Audit subject. Recurring scopes include the period, so each threshold is
    recorded once per day or month rather than once ever."""
    period = period_key(scope, now)
    base = f"budget:{scope.value}:{scope_id}"
    return f"{base}:{period}" if period else base


class CheckBudget:
    def __init__(
        self,
        budgets: BudgetPort,
        spend: SpendPort,
        audit: AuditLogPort,
        alerts: BudgetAlertPort,
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> None:
        self._budgets = budgets
        self._spend = spend
        self._audit = audit
        self._alerts = alerts
        self._clock = clock

    def execute(self, request: BudgetCheckRequest) -> BudgetVerdict:
        now = self._clock()
        # Every scope is assessed even after one is exceeded, so each scope's
        # own events are recorded; the first exceeded scope is reported.
        denied: BudgetVerdict | None = None
        for scope, scope_id in request.scope_ids.items():
            verdict = self._check_scope(scope, scope_id, request, now)
            if denied is None and not verdict.allowed:
                denied = verdict
        return denied or BudgetVerdict(allowed=True)

    def _check_scope(
        self, scope: BudgetScope, scope_id: str, request: BudgetCheckRequest, now: datetime
    ) -> BudgetVerdict:
        budget = self._budgets.get(scope, scope_id)
        if budget is None:
            return BudgetVerdict(allowed=True)

        spent = self._spend.spent(scope, scope_id, now)
        if spent is None:
            # The cap exists but cost cannot be attributed to this scope yet, so
            # it cannot be enforced. A founder-set cap is being ignored: say so
            # in the audit log (durable, once per cap) as well as the process log.
            self._audit.append_once(
                "budget.scope_not_enforced", _ACTOR, _subject(scope, scope_id, now)
            )
            _log.warning(
                "budget.scope_skipped scope=%s scope_id=%s reason=spend_not_attributable",
                scope.value,
                scope_id,
            )
            return BudgetVerdict(allowed=True)

        assessment = assess(budget.cap, spent, request.worst_case_cost)
        subject = _subject(scope, scope_id, now)
        for threshold in assessment.crossed:
            if not self._audit.append_once(f"budget.threshold_{threshold}", _ACTOR, subject):
                continue
            if threshold >= _ALERT_THRESHOLD:
                self._alerts.notify_founder(scope, scope_id, threshold, subject)

        if not assessment.exceeded:
            return BudgetVerdict(allowed=True)

        self._audit.append_once("budget.exceeded", _ACTOR, subject)
        return BudgetVerdict(
            allowed=False,
            scope=scope,
            scope_id=scope_id,
            reason=(
                f"{scope.value} budget '{scope_id}' exceeded: spent {spent} + "
                f"reserved {request.worst_case_cost} > cap {budget.cap}"
            ),
        )
