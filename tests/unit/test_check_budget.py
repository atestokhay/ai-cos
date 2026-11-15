"""CheckBudget against in-memory ports."""

import uuid
from datetime import datetime, timezone
from decimal import Decimal

import pytest

from core.contracts.governance import BudgetCheckRequest, BudgetScope
from core.governance.application.check_budget import CheckBudget
from core.governance.domain.entities import Budget

_NOW = datetime(2026, 11, 15, 12, tzinfo=timezone.utc)


class FakeBudgets:
    def __init__(self, caps: dict[tuple[BudgetScope, str], str]) -> None:
        self._caps = caps

    def get(self, scope, scope_id):
        cap = self._caps.get((scope, scope_id))
        if cap is None:
            return None
        return Budget(
            id=uuid.uuid4(), scope=scope, scope_id=scope_id, cap=Decimal(cap), set_by="founder"
        )


class FakeSpend:
    """Spend per scope; a scope missing from the map is not attributable."""

    def __init__(self, spent: dict[BudgetScope, str]) -> None:
        self.spent_by_scope = spent

    def spent(self, scope, scope_id, now):
        value = self.spent_by_scope.get(scope)
        return None if value is None else Decimal(value)


class FakeAudit:
    def __init__(self) -> None:
        self.rows: list[tuple[str, str, str]] = []

    def append(self, event, actor, subject):
        self.rows.append((event, actor, subject))

    def append_once(self, event, actor, subject):
        if any((e, s) == (event, subject) for e, _, s in self.rows):
            return False
        self.rows.append((event, actor, subject))
        return True

    @property
    def events(self) -> list[str]:
        return [e for e, _, _ in self.rows]


class FakeAlerts:
    def __init__(self) -> None:
        self.sent: list[tuple[BudgetScope, str, int]] = []

    def notify_founder(self, scope, scope_id, threshold, subject):
        self.sent.append((scope, scope_id, threshold))


def _check(caps, spent):
    audit, alerts, spend = FakeAudit(), FakeAlerts(), FakeSpend(spent)
    use_case = CheckBudget(FakeBudgets(caps), spend, audit, alerts, clock=lambda: _NOW)
    return use_case, audit, alerts, spend


def _request(cost: str, **scope_ids: str) -> BudgetCheckRequest:
    return BudgetCheckRequest(
        worst_case_cost=Decimal(cost),
        scope_ids={BudgetScope(k): v for k, v in scope_ids.items()},
    )


DAY = {(BudgetScope.DAY, "global"): "100"}


class TestThresholds:
    def test_below_50_percent_records_nothing(self):
        check, audit, alerts, _ = _check(DAY, {BudgetScope.DAY: "10"})
        assert check.execute(_request("5", day="global")).allowed is True
        assert audit.rows == [] and alerts.sent == []

    def test_50_percent_records_an_event_without_alerting(self):
        check, audit, alerts, _ = _check(DAY, {BudgetScope.DAY: "45"})
        assert check.execute(_request("5", day="global")).allowed is True
        assert audit.rows == [
            ("budget.threshold_50", "governance", "budget:day:global:2026-11-15")
        ]
        assert alerts.sent == []

    def test_80_percent_records_a_separate_event_and_alerts_the_founder(self):
        check, audit, alerts, _ = _check(DAY, {BudgetScope.DAY: "75"})
        assert check.execute(_request("5", day="global")).allowed is True
        assert audit.events == ["budget.threshold_50", "budget.threshold_80"]
        assert alerts.sent == [(BudgetScope.DAY, "global", 80)]

    def test_over_100_percent_blocks_and_records_it(self):
        check, audit, _, _ = _check(DAY, {BudgetScope.DAY: "98"})
        verdict = check.execute(_request("5", day="global"))
        assert verdict.allowed is False
        assert (verdict.scope, verdict.scope_id) == (BudgetScope.DAY, "global")
        assert "exceeded" in verdict.reason
        assert audit.events[-1] == "budget.exceeded"

    def test_exactly_100_percent_is_allowed(self):
        check, _, _, _ = _check(DAY, {BudgetScope.DAY: "95"})
        assert check.execute(_request("5", day="global")).allowed is True

    def test_each_threshold_is_recorded_once_per_period(self):
        check, audit, alerts, spend = _check(DAY, {BudgetScope.DAY: "45"})
        check.execute(_request("5", day="global"))
        check.execute(_request("5", day="global"))
        spend.spent_by_scope[BudgetScope.DAY] = "80"
        check.execute(_request("5", day="global"))
        check.execute(_request("5", day="global"))
        assert audit.events == ["budget.threshold_50", "budget.threshold_80"]
        assert len(alerts.sent) == 1

    def test_a_new_day_records_its_thresholds_again(self):
        audit, alerts = FakeAudit(), FakeAlerts()
        clock = [_NOW]
        check = CheckBudget(
            FakeBudgets(DAY), FakeSpend({BudgetScope.DAY: "50"}), audit, alerts,
            clock=lambda: clock[0],
        )
        check.execute(_request("1", day="global"))
        clock[0] = _NOW.replace(day=16)
        check.execute(_request("1", day="global"))
        assert [s for _, _, s in audit.rows] == [
            "budget:day:global:2026-11-15",
            "budget:day:global:2026-11-16",
        ]


class TestScopes:
    def test_no_cap_means_no_limit(self):
        check, audit, _, _ = _check({}, {BudgetScope.DAY: "1000000"})
        assert check.execute(_request("1000", day="global", month="global")).allowed is True
        assert audit.rows == []

    def test_month_is_checked_independently_of_day(self):
        caps = {(BudgetScope.DAY, "global"): "100", (BudgetScope.MONTH, "global"): "200"}
        check, audit, _, _ = _check(caps, {BudgetScope.DAY: "1", BudgetScope.MONTH: "199"})
        verdict = check.execute(_request("5", day="global", month="global"))
        assert (verdict.allowed, verdict.scope) == (False, BudgetScope.MONTH)
        assert ("budget.exceeded", "governance", "budget:month:global:2026-11") in audit.rows

    def test_run_scope_uses_the_run_id_and_has_no_period(self):
        run_id = str(uuid.uuid4())
        check, audit, _, _ = _check({(BudgetScope.RUN, run_id): "10"}, {BudgetScope.RUN: "9"})
        verdict = check.execute(_request("2", run=run_id))
        assert (verdict.allowed, verdict.scope_id) == (False, run_id)
        assert audit.rows[-1][2] == f"budget:run:{run_id}"

    def test_a_scope_without_an_id_is_not_checked(self):
        run_id = str(uuid.uuid4())
        check, _, _, _ = _check({(BudgetScope.RUN, run_id): "0"}, {BudgetScope.RUN: "999"})
        # the request names no run, so the run cap is never looked up
        assert check.execute(_request("5", day="global")).allowed is True

    @pytest.mark.parametrize(
        "scope", [BudgetScope.TASK, BudgetScope.PROJECT, BudgetScope.DEPARTMENT]
    )
    def test_cap_on_a_scope_whose_spend_cannot_be_attributed_is_skipped_and_logged(
        self, scope, caplog
    ):
        """The mechanism exists for all six scopes, but cost_ledger cannot yet
        attribute spend to task, project or department. A cap there is NOT
        enforced; the skip is written to the audit log once per cap and logged
        at WARNING, so it is never silent."""
        check, audit, alerts, _ = _check({(scope, "some-id"): "0"}, {})
        with caplog.at_level("WARNING"):
            verdict = check.execute(_request("5", **{scope.value: "some-id"}))
            check.execute(_request("5", **{scope.value: "some-id"}))
        assert verdict.allowed is True
        assert audit.rows == [
            ("budget.scope_not_enforced", "governance", f"budget:{scope.value}:some-id")
        ]
        assert alerts.sent == []
        assert (
            f"budget.scope_skipped scope={scope.value} scope_id=some-id "
            "reason=spend_not_attributable" in caplog.text
        )

    def test_an_exceeded_scope_still_lets_other_scopes_record_their_events(self):
        caps = {(BudgetScope.DAY, "global"): "10", (BudgetScope.MONTH, "global"): "100"}
        check, audit, _, _ = _check(caps, {BudgetScope.DAY: "10", BudgetScope.MONTH: "55"})
        verdict = check.execute(_request("1", day="global", month="global"))
        assert (verdict.allowed, verdict.scope) == (False, BudgetScope.DAY)
        assert ("budget.threshold_50", "governance", "budget:month:global:2026-11") in audit.rows
