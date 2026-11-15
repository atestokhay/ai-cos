"""Unit tests for governance integration with the Gateway ExecutionPipeline."""

from unittest.mock import MagicMock

import pytest

from apps.gateway.adapters.base import (
    BudgetExceededError,
    GovernanceDeniedError,
    ProviderTransientError,
)
from apps.gateway.execution.pipeline import ExecutionPipeline, ExecutionPipelineConfig
from core.contracts.governance import (
    ActionContext,
    BudgetScope,
    BudgetVerdict,
    Decision,
    EmergencyLevel,
    EmergencyStateDTO,
    GovernanceVerdict,
    PermissionLevel,
)
from core.contracts.model_router import ModelCallRequest, ModelCallResponse, UsageSummary
from core.model_router.domain.models import ModelCapability, ModelSpec, ProviderTier
from decimal import Decimal
import uuid


def _spec() -> ModelSpec:
    return ModelSpec(
        model_id="m",
        provider="p",
        provider_model_id="pm",
        tier=ProviderTier.FAST,
        capabilities=frozenset({ModelCapability.TEXT}),
        context_window=4096,
        max_output_tokens=1024,
        input_price_per_mtok=Decimal("1"),
        output_price_per_mtok=Decimal("2"),
        cache_read_price_per_mtok=Decimal("0.5"),
        enabled=True,
    )


def _request() -> ModelCallRequest:
    return ModelCallRequest(
        model_id="m",
        messages=[{"role": "user", "content": "hi"}],
    )


def _response() -> ModelCallResponse:
    return ModelCallResponse(
        model_id="m",
        provider="p",
        provider_model_id="pm",
        content="hello",
        usage=UsageSummary(
            input_tokens=10, output_tokens=5, cache_read_tokens=0, cache_write_tokens=0
        ),
        finish_reason="stop",
    )


def _allow_verdict() -> GovernanceVerdict:
    return GovernanceVerdict(
        decision=Decision.ALLOW,
        permission_level=PermissionLevel.L0,
        reason="allowed",
        approval_required=False,
    )


def _deny_verdict() -> GovernanceVerdict:
    return GovernanceVerdict(
        decision=Decision.DENY,
        permission_level=PermissionLevel.L4,
        reason="denied by policy",
        approval_required=False,
    )


class TestGovernanceIsMandatory:
    def test_pipeline_cannot_be_built_without_governance(self):
        with pytest.raises(TypeError):
            ExecutionPipeline(adapters={"p": MagicMock()})

    def test_pipeline_rejects_governance_none(self):
        with pytest.raises(ValueError, match="GovernancePort"):
            ExecutionPipeline(adapters={"p": MagicMock()}, governance=None)


class TestGovernanceDeny:
    def test_governance_deny_raises_before_provider_call(self):
        adapter = MagicMock()
        governance = MagicMock()
        governance.emergency_state.return_value = None
        governance.admit.return_value = _deny_verdict()

        pipeline = ExecutionPipeline(
            adapters={"p": adapter},
            config=ExecutionPipelineConfig(max_attempts=3),
            governance=governance,
        )
        with pytest.raises(GovernanceDeniedError):
            pipeline.execute(_request(), _spec())

        adapter.execute.assert_not_called()

    def test_governance_deny_is_not_retried(self):
        adapter = MagicMock()
        governance = MagicMock()
        governance.emergency_state.return_value = None
        governance.admit.return_value = _deny_verdict()

        pipeline = ExecutionPipeline(
            adapters={"p": adapter},
            config=ExecutionPipelineConfig(max_attempts=3),
            governance=governance,
        )
        with pytest.raises(GovernanceDeniedError):
            pipeline.execute(_request(), _spec())

        # Governance is called once; adapter is never called.
        governance.admit.assert_called_once()
        adapter.execute.assert_not_called()


class TestEmergencyState:
    def test_active_emergency_state_blocks_pipeline(self):
        adapter = MagicMock()
        governance = MagicMock()
        governance.emergency_state.return_value = EmergencyStateDTO(
            level=EmergencyLevel.COMPANY_WIDE_STOP,
            scope="all",
        )

        pipeline = ExecutionPipeline(
            adapters={"p": adapter},
            config=ExecutionPipelineConfig(max_attempts=1),
            governance=governance,
        )
        with pytest.raises(GovernanceDeniedError, match="emergency"):
            pipeline.execute(_request(), _spec())

        adapter.execute.assert_not_called()
        # admit() should not be called if emergency state is active
        governance.admit.assert_not_called()

    def test_no_emergency_state_proceeds(self):
        adapter = MagicMock()
        adapter.execute.return_value = _response()
        governance = MagicMock()
        governance.emergency_state.return_value = None
        governance.admit.return_value = _allow_verdict()

        pipeline = ExecutionPipeline(
            adapters={"p": adapter},
            config=ExecutionPipelineConfig(max_attempts=1),
            governance=governance,
        )
        result = pipeline.execute(_request(), _spec())
        assert result.content == "hello"


def _governance(*, budget: BudgetVerdict | None = None, verdict=None) -> MagicMock:
    governance = MagicMock()
    governance.emergency_state.return_value = None
    governance.admit.return_value = verdict or _allow_verdict()
    governance.check_budget.return_value = budget or BudgetVerdict(allowed=True)
    return governance


def _pipeline(adapter, governance, **kwargs) -> ExecutionPipeline:
    return ExecutionPipeline(
        adapters={"p": adapter},
        governance=governance,
        config=ExecutionPipelineConfig(max_attempts=3, backoff_base_seconds=0.0),
        **kwargs,
    )


_DENIED = BudgetVerdict(
    allowed=False, scope=BudgetScope.DAY, scope_id="global", reason="day budget exceeded"
)


class TestAdmissionOrder:
    def test_order_is_emergency_policy_budget_then_provider(self):
        calls: list[str] = []
        adapter = MagicMock()
        adapter.execute.side_effect = lambda *a: calls.append("provider") or _response()
        governance = MagicMock()
        governance.emergency_state.side_effect = lambda: calls.append("emergency")
        governance.admit.side_effect = lambda ctx: calls.append("policy") or _allow_verdict()
        governance.check_budget.side_effect = (
            lambda req: calls.append("budget") or BudgetVerdict(allowed=True)
        )

        _pipeline(adapter, governance).execute(_request(), _spec())

        assert calls == ["emergency", "policy", "budget", "provider"]

    def test_policy_deny_skips_the_budget_check(self):
        governance = _governance(verdict=_deny_verdict())
        with pytest.raises(GovernanceDeniedError):
            _pipeline(MagicMock(), governance).execute(_request(), _spec())
        governance.check_budget.assert_not_called()

    def test_approval_required_is_denied_before_budget_and_provider(self):
        adapter = MagicMock()
        needs_approval = GovernanceVerdict(
            decision=Decision.ALLOW,
            permission_level=PermissionLevel.L3,
            reason="l3",
            approval_required=True,
        )
        governance = _governance(verdict=needs_approval)
        with pytest.raises(GovernanceDeniedError, match="approval"):
            _pipeline(adapter, governance).execute(_request(), _spec())
        governance.check_budget.assert_not_called()
        adapter.execute.assert_not_called()


class TestBudget:
    def test_exceeded_budget_blocks_before_the_provider_call(self):
        adapter = MagicMock()
        governance = _governance(budget=_DENIED)
        with pytest.raises(BudgetExceededError, match="day budget exceeded"):
            _pipeline(adapter, governance).execute(_request(), _spec())
        adapter.execute.assert_not_called()

    def test_budget_exceeded_is_a_governance_denial_and_not_retried(self):
        assert issubclass(BudgetExceededError, GovernanceDeniedError)
        governance = _governance(budget=_DENIED)
        with pytest.raises(GovernanceDeniedError):
            _pipeline(MagicMock(), governance).execute(_request(), _spec())
        governance.check_budget.assert_called_once()

    def test_budget_is_reserved_once_even_when_the_provider_is_retried(self):
        adapter = MagicMock()
        adapter.execute.side_effect = [ProviderTransientError("503"), _response()]
        governance = _governance()
        _pipeline(adapter, governance).execute(_request(), _spec())
        assert adapter.execute.call_count == 2
        governance.check_budget.assert_called_once()

    def test_reserves_worst_case_cost_for_day_and_month(self):
        governance = _governance()
        adapter = MagicMock()
        adapter.execute.return_value = _response()

        _pipeline(adapter, governance).execute(_request(), _spec())

        request = governance.check_budget.call_args[0][0]
        # FAST tier: 4000 input tokens at 1/Mtok + 1024 output tokens at 2/Mtok
        assert request.worst_case_cost == Decimal("0.006048")
        assert request.scope_ids == {
            BudgetScope.DAY: "global",
            BudgetScope.MONTH: "global",
        }

    def test_run_scope_is_checked_only_when_the_request_names_a_run(self, caplog):
        governance = _governance()
        adapter = MagicMock()
        adapter.execute.return_value = _response()
        run_id = uuid.uuid4()
        request = ModelCallRequest(
            model_id="m", messages=[{"role": "user", "content": "hi"}], run_id=run_id
        )

        _pipeline(adapter, governance).execute(request, _spec())
        assert governance.check_budget.call_args[0][0].scope_ids[BudgetScope.RUN] == str(run_id)

        with caplog.at_level("INFO"):
            _pipeline(adapter, governance).execute(_request(), _spec())
        assert BudgetScope.RUN not in governance.check_budget.call_args[0][0].scope_ids
        assert "budget.scope_skipped scope=run reason=no_run_id" in caplog.text

    def test_stream_is_blocked_by_an_exceeded_budget(self):
        adapter = MagicMock()
        governance = _governance(budget=_DENIED)
        with pytest.raises(BudgetExceededError):
            list(_pipeline(adapter, governance).stream(_request(), _spec()))
        adapter.stream.assert_not_called()


class TestUsageAttribution:
    def test_usage_record_carries_the_run_id(self):
        adapter = MagicMock()
        adapter.execute.return_value = _response()
        track = MagicMock()
        run_id = uuid.uuid4()
        request = ModelCallRequest(
            model_id="m", messages=[{"role": "user", "content": "hi"}], run_id=run_id
        )
        _pipeline(adapter, _governance(), track_usage=track).execute(request, _spec())
        assert track.call_args[0][0].run_id == run_id

    def test_streamed_call_is_recorded_with_its_usage(self):
        from core.model_router.domain.streaming import TextChunk, UsageMetadata

        adapter = MagicMock()
        adapter.stream.return_value = iter(
            [
                TextChunk(content="hi"),
                UsageMetadata(
                    input_tokens=100, output_tokens=50, cache_read_tokens=0, cache_write_tokens=0
                ),
            ]
        )
        track = MagicMock()

        events = list(
            _pipeline(adapter, _governance(), track_usage=track).stream(_request(), _spec())
        )

        assert len(events) == 2
        record = track.call_args[0][0]
        assert track.call_count == 1
        assert record.usage.output_tokens == 50
        assert record.cost_usd == Decimal("0.0002")  # 100 * 1/Mtok + 50 * 2/Mtok
        assert record.error_code is None

    def test_failed_stream_is_recorded_with_an_error_code(self):
        adapter = MagicMock()
        adapter.stream.side_effect = ProviderTransientError("503")
        track = MagicMock()
        with pytest.raises(ProviderTransientError):
            list(_pipeline(adapter, _governance(), track_usage=track).stream(_request(), _spec()))
        record = track.call_args[0][0]
        assert (record.usage, record.error_code) == (None, "ProviderTransientError")
