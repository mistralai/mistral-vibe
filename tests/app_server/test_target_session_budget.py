"""The run budget a target Session's model calls ask, as the local runtime's."""

from __future__ import annotations

from dataclasses import replace

import pytest

from mistralai_vibe_local_harness.vibe import (
    CompletionPricing,
    LocalModelRoute,
    LocalRuntimeAdapterConfig,
)
from vibe.core.llm.completion_budget import CompletionSpendBudget

_target_session_store = pytest.importorskip("vibe.app_server._target_session_store")
_budget = pytest.importorskip("mistralai.vibe.harness.runtime.completion.budget")
_completion_models = pytest.importorskip(
    "mistralai.vibe.harness.runtime.completion.models"
)
_completion_config = pytest.importorskip(
    "mistralai.vibe.harness.runtime.completion.config"
)

_PRICE = CompletionPricing(input_per_million=1.0, output_per_million=2.0)


def _derived(*, agent: CompletionPricing | None) -> LocalRuntimeAdapterConfig:
    return replace(
        LocalRuntimeAdapterConfig(),
        active_model=LocalModelRoute(model="agent-model", pricing=agent),
        compaction_model=LocalModelRoute(model="summary-model", pricing=_PRICE),
    )


def _call(model: str) -> object:
    return _completion_config.MistralCompletionConfig(model=model)


@pytest.mark.asyncio
async def test_a_model_without_a_price_under_a_price_limit_fails_the_turn() -> None:
    # Prepare
    derived = _derived(agent=None)
    budget = _target_session_store._TargetBudget(
        CompletionSpendBudget(max_price=1.0), lambda: derived
    )

    # Do
    stop = await budget.admission(_call("agent-model"))

    # Assert
    assert stop == _budget.CompletionBudgetStop("pricing_unavailable", ends_turn="fail")


@pytest.mark.asyncio
async def test_each_call_is_charged_at_its_models_route_price() -> None:
    """The compaction model's price charges a compaction call, whatever the agent's."""
    # Prepare
    derived = _derived(agent=None)
    budget = _target_session_store._TargetBudget(
        CompletionSpendBudget(max_price=0.0002), lambda: derived
    )
    usage = _completion_models.CompletionUsage(input_tokens=100, output_tokens=50)

    # Do
    admitted = await budget.admission(_call("summary-model"))
    await budget.record(usage, _call("summary-model"))
    spent = await budget.admission(_call("summary-model"))

    # Assert
    assert admitted is None
    assert spent == _budget.CompletionBudgetStop("price_limit", ends_turn="interrupt")


@pytest.mark.asyncio
async def test_a_call_counts_its_input_and_output_whatever_total_the_provider_reports() -> (
    None
):
    """As the local runtime counts it; a provider total with reasoning in it
    neither fails the Session nor spends the limit early.
    """
    # Prepare
    derived = _derived(agent=_PRICE)
    budget = _target_session_store._TargetBudget(
        CompletionSpendBudget(max_total_tokens=151), lambda: derived
    )
    usage = _completion_models.CompletionUsage(
        input_tokens=100, output_tokens=50, reasoning_tokens=30, total_tokens=180
    )

    # Do
    await budget.record(usage, _call("agent-model"))

    # Assert
    assert await budget.admission(_call("agent-model")) is None


def test_a_sessions_budget_is_read_by_the_runtime_it_was_built_for() -> None:
    """*Prepare*: A target Session's budget (Vibe's) and a local one's.
    *Do*: Read each for the local runtime and for a target Session.
    *Assert*: The local runtime gets only the local runtime's; a target
        Session only Vibe's, and refuses the local runtime's.
    """
    # Prepare
    from mistralai_vibe_local_harness.vibe import SharedCompletionBudget
    from vibe.app_server._unified_harness_backend_adapter import CompletionBudgetSlot

    ours = CompletionBudgetSlot(CompletionSpendBudget(max_price=1.0))
    local = CompletionBudgetSlot(SharedCompletionBudget(max_price=1.0))

    # Do / Assert
    assert ours.local is None and ours.target is ours.budget
    assert local.local is local.budget
    with pytest.raises(TypeError):
        _ = local.target
    assert CompletionBudgetSlot().local is None
    assert CompletionBudgetSlot().target is None
