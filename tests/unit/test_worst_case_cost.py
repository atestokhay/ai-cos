from decimal import Decimal

import pytest

from core.model_router.domain.models import ModelCapability, ModelSpec, ProviderTier
from core.model_router.domain.pricing import CONTEXT_BUDGET_TOKENS, worst_case_cost


def _spec(tier: ProviderTier, context_window: int = 65_536, max_output: int = 8_192) -> ModelSpec:
    return ModelSpec(
        model_id="m",
        provider="p",
        provider_model_id="pm",
        tier=tier,
        capabilities=frozenset({ModelCapability.TEXT}),
        context_window=context_window,
        max_output_tokens=max_output,
        input_price_per_mtok=Decimal("1"),
        output_price_per_mtok=Decimal("2"),
        cache_read_price_per_mtok=Decimal("0.1"),
        enabled=True,
    )


def test_context_budgets_match_architecture_section_6_1():
    assert CONTEXT_BUDGET_TOKENS == {
        ProviderTier.FAST: 4_000,
        ProviderTier.REASON: 12_000,
        ProviderTier.DEEP: 30_000,
    }


@pytest.mark.parametrize(
    ("tier", "input_tokens"),
    [(ProviderTier.FAST, 4_000), (ProviderTier.REASON, 12_000), (ProviderTier.DEEP, 30_000)],
)
def test_without_max_tokens_output_is_the_models_limit(tier, input_tokens):
    # the context budget is the INPUT side; it is not used as an output cap
    expected = (Decimal(input_tokens) * 1 + Decimal(8_192) * 2) / Decimal(1_000_000)
    assert worst_case_cost(_spec(tier), None) == expected


def test_max_tokens_bounds_the_output_side():
    expected = (Decimal(4_000) * 1 + Decimal(500) * 2) / Decimal(1_000_000)
    assert worst_case_cost(_spec(ProviderTier.FAST), 500) == expected


def test_max_tokens_above_the_models_limit_is_capped():
    assert worst_case_cost(_spec(ProviderTier.FAST), 1_000_000) == worst_case_cost(
        _spec(ProviderTier.FAST), None
    )


def test_input_is_capped_by_a_small_context_window():
    spec = _spec(ProviderTier.DEEP, context_window=8_000)
    expected = (Decimal(8_000) * 1 + Decimal(8_192) * 2) / Decimal(1_000_000)
    assert worst_case_cost(spec, None) == expected


def test_input_is_priced_without_the_cache_discount():
    assert worst_case_cost(_spec(ProviderTier.FAST), 0) == Decimal("0.004")
