"""Worst-case cost of a model call, reserved against budgets before the call."""

from decimal import Decimal

from core.model_router.domain.models import ModelSpec, ProviderTier

# Context (input) budget per tier — starting assumptions from architecture §6.1.
# The gateway does not enforce these yet, so the input side of the estimate is an
# assumption until real runs are measured (architecture §10).
CONTEXT_BUDGET_TOKENS: dict[ProviderTier, int] = {
    ProviderTier.FAST: 4_000,
    ProviderTier.REASON: 12_000,
    ProviderTier.DEEP: 30_000,
}

_MTOK = Decimal("1000000")


def worst_case_cost(spec: ModelSpec, max_tokens: int | None) -> Decimal:
    """Upper estimate of what one call can cost.

    Input: the tier's context budget, capped by the model's context window, at
    the full input price (no cache discount). Output: the request's max_tokens,
    capped by the model's output limit; the model's limit when none is given.
    """
    input_tokens = min(CONTEXT_BUDGET_TOKENS[spec.tier], spec.context_window)
    output_tokens = (
        spec.max_output_tokens
        if max_tokens is None
        else min(max_tokens, spec.max_output_tokens)
    )
    return (
        Decimal(input_tokens) * spec.input_price_per_mtok
        + Decimal(output_tokens) * spec.output_price_per_mtok
    ) / _MTOK
