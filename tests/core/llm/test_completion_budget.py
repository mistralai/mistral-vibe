"""Vibe's completion budget, which target Sessions take, counts as the local
runtime's does, which local Sessions take.
"""

from __future__ import annotations

import pytest

from vibe.core.llm.completion_budget import CompletionSpendBudget, CompletionTokens

local = pytest.importorskip("mistralai_vibe_local_harness.vibe")
protocol = pytest.importorskip("mistralai_vibe_local_harness.protocol")

_PRICE = local.CompletionPricing(
    input_per_million=2.0, output_per_million=8.0, cached_input_per_million=0.5
)

# Each call: (input tokens, output tokens, cached input tokens, priced).
_SCENARIOS = {
    "under every limit": (
        {"max_total_tokens": 1_000, "max_price": 1.0},
        [(100, 50, 0, True)],
    ),
    "token limit reached": ({"max_total_tokens": 150}, [(100, 50, 0, True)] * 2),
    "price limit reached": ({"max_price": 0.0006}, [(100, 50, 0, True)] * 2),
    "cached input at its own price": (
        {"max_price": 0.00045},
        [(100, 50, 80, True)] * 2,
    ),
    "zero price ceiling": (
        {"max_price": 0.0},
        [(0, 0, 0, True), (1, 0, 0, True), (1, 0, 0, True)],
    ),
    "unpriced model under a price limit": ({"max_price": 1.0}, [(10, 10, 0, False)]),
    "unpriced model under a token limit only": (
        {"max_total_tokens": 100},
        [(10, 10, 0, False)] * 2,
    ),
}


async def _reasons(
    budget: object, calls: list[tuple[int, int, int, bool]], *, ours: bool
) -> list[str | None]:
    seen: list[str | None] = []
    for input_tokens, output_tokens, cached, priced in calls:
        pricing = _PRICE if priced else None
        seen.append(await budget.admission_reason(pricing))  # type: ignore[attr-defined]
        usage = (
            CompletionTokens(input_tokens, output_tokens, cached)
            if ours
            else protocol.RustTokenUsage(
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                total_tokens=input_tokens + output_tokens,
                cached_input_tokens=cached,
            )
        )
        await budget.record(usage, pricing)  # type: ignore[attr-defined]
    seen.append(await budget.admission_reason(_PRICE))  # type: ignore[attr-defined]
    return seen


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", list(_SCENARIOS))
async def test_vibe_budget_admits_and_refuses_as_the_local_runtime_budget(
    scenario: str,
) -> None:
    """*Prepare*: The same limits on Vibe's budget and on the local runtime's.
    *Do*: Admit and charge the same calls on each.
    *Assert*: Each refuses the same call, with the same reason.
    """
    # Prepare
    limits, calls = _SCENARIOS[scenario]

    # Do
    ours = await _reasons(CompletionSpendBudget(**limits), calls, ours=True)
    theirs = await _reasons(local.SharedCompletionBudget(**limits), calls, ours=False)

    # Assert
    assert ours == theirs


@pytest.mark.parametrize(
    "limits",
    [{}, {"max_total_tokens": -1}, {"max_price": -0.1}, {"max_price": float("nan")}],
)
def test_vibe_budget_refuses_the_limits_the_local_runtime_refuses(
    limits: dict[str, float],
) -> None:
    # Do / Assert
    with pytest.raises(ValueError):
        CompletionSpendBudget(**limits)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        local.SharedCompletionBudget(**limits)
