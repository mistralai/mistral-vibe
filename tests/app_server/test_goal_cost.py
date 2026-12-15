from __future__ import annotations

import pytest

from vibe.app_server._goal_cost import GoalSpend, GoalSpendMeter, ModelRates
from vibe.app_server.models import GoalModelCost, TokenUsage

LARGE = ModelRates("Mistral Large", 2.0, 6.0, 0.2)
OPUS = ModelRates("Claude Opus", 5.0, 25.0, None)
GLM = ModelRates("GLM", 0.0, 0.0, None)


def _usage(prompt: int, completion: int = 0, cached: int = 0) -> TokenUsage:
    return TokenUsage(
        input_tokens=prompt,
        output_tokens=completion,
        total_tokens=prompt + completion,
        cached_input_tokens=cached,
    )


def _meter_spend(*steps: tuple[str, TokenUsage, ModelRates]) -> GoalSpend:
    meter = GoalSpendMeter()
    for session_id, usage, rates in steps:
        meter.observe([(session_id, usage)], lambda _sid, rates=rates: rates)
    return meter.total


def test_only_unpriced_usage_has_no_cost() -> None:
    """*Prepare*: A session that only used a model without configured rates.
    *Do*: Read its cost.
    *Assert*: There is none, rather than $0.
    """
    spend = _meter_spend(("root", _usage(1_000_000, 1_000), GLM))

    assert spend.cost() is None


def test_only_unpriced_usage_under_a_cost_budget_is_a_partial_zero_cost() -> None:
    """*Prepare*: A goal with a cost budget that only used an unpriced model.
    *Do*: Read its cost.
    *Assert*: A partial $0 naming the model, so the budget's gap shows.
    """
    spend = _meter_spend(("root", _usage(1_000_000, 1_000), GLM))

    cost = spend.cost(cost_budgeted=True)

    assert cost is not None
    assert cost.amount_usd == 0
    assert cost.is_partial
    assert [(m.model, m.amount_usd) for m in cost.models] == [("GLM", None)]
    assert GoalSpend().cost(cost_budgeted=True) is None


def test_a_priced_model_with_a_cache_rate_is_exact() -> None:
    """*Prepare*: A session on a model with input, cached and output rates.
    *Do*: Read its cost.
    *Assert*: Every token is priced; the cost is complete.
    """
    spend = _meter_spend(("root", _usage(1_000_000, 100_000, cached=500_000), LARGE))

    cost = spend.cost()
    assert cost is not None
    assert cost.amount_usd == pytest.approx(0.5 * 2.0 + 0.5 * 0.2 + 0.1 * 6.0)
    assert not cost.is_partial


def test_cached_tokens_without_a_cache_rate_are_billed_at_the_input_rate() -> None:
    """*Prepare*: A session on a model without a cached input rate.
    *Do*: Read its cost.
    *Assert*: Cached tokens cost the input rate, as in ``/status`` and the
    spend cap.
    """
    spend = _meter_spend(("root", _usage(1_000_000, 0, cached=600_000), OPUS))

    cost = spend.cost()
    assert cost is not None
    assert cost.amount_usd == pytest.approx(1.0 * 5.0)
    assert not cost.is_partial
    assert cost.models == [GoalModelCost(model="Claude Opus", amount_usd=5.0)]


def test_a_model_switch_keeps_each_usage_at_its_model_s_rates() -> None:
    """*Prepare*: A session that spends on an unpriced model, then switches to
    a priced one.
    *Do*: Read the cost after both.
    *Assert*: Only the priced model's growth is priced; the cost is partial
    and lists both models in first-used order.
    """
    spend = _meter_spend(
        ("root", _usage(1_000_000), GLM), ("root", _usage(2_000_000), OPUS)
    )

    cost = spend.cost()
    assert cost is not None
    assert cost.amount_usd == pytest.approx(5.0)
    assert cost.is_partial
    assert [model.model for model in cost.models] == ["GLM", "Claude Opus"]
    assert cost.models[0].amount_usd is None


def test_models_sharing_a_display_name_keep_separate_spends() -> None:
    """*Prepare*: Two aliases shown as "Large", one priced and one not.
    *Do*: Spend on the priced one, then switch to the unpriced one.
    *Assert*: The cost lists both, each label naming its alias, only the
    priced one with an amount, and is partial.
    """
    priced = ModelRates("Large", 2.0, 6.0, 0.2, alias="large-priced")
    unpriced = ModelRates("Large", alias="large-local")

    spend = _meter_spend(
        ("root", _usage(1_000_000), priced), ("root", _usage(2_000_000), unpriced)
    )

    cost = spend.cost()
    assert cost is not None
    assert cost.is_partial
    assert [(m.model, m.amount_usd) for m in cost.models] == [
        ("Large (large-priced)", pytest.approx(2.0)),
        ("Large (large-local)", None),
    ]


def test_usage_going_down_never_books_twice() -> None:
    """*Prepare*: A session seen at 1M tokens, then at a stale 500K, then at 1.2M.
    *Do*: Read the cost.
    *Assert*: Only 1.2M tokens are booked.
    """
    spend = _meter_spend(
        ("root", _usage(1_000_000), OPUS),
        ("root", _usage(500_000), OPUS),
        ("root", _usage(1_200_000), OPUS),
    )

    cost = spend.cost()
    assert cost is not None
    assert cost.amount_usd == pytest.approx(1.2 * 5.0)


def test_subagents_are_booked_at_their_own_rates() -> None:
    """*Prepare*: A root on one model and a subagent on another.
    *Do*: Observe both together.
    *Assert*: Each is priced at its own rates.
    """
    meter = GoalSpendMeter()
    rates = {"root": LARGE, "child": OPUS}

    spend = meter.observe(
        [("root", _usage(1_000_000)), ("child", _usage(1_000_000))],
        lambda session_id: rates[session_id],
    )

    cost = spend.cost()
    assert cost is not None
    assert [(m.model, m.amount_usd) for m in cost.models] == [
        ("Mistral Large", pytest.approx(2.0)),
        ("Claude Opus", pytest.approx(5.0)),
    ]


def test_a_turn_s_spend_is_the_difference_and_never_negative() -> None:
    """*Prepare*: A session total at a turn's start and later.
    *Do*: Subtract the start from the later total, and the other way round.
    *Assert*: The difference is the turn's share; the reverse is empty.
    """
    start = _meter_spend(("root", _usage(1_000_000), OPUS))
    meter = GoalSpendMeter()
    meter.observe([("root", _usage(1_000_000))], lambda _sid: OPUS)
    later = meter.observe([("root", _usage(1_500_000))], lambda _sid: LARGE)

    turn = later.minus(start)

    cost = turn.cost()
    assert cost is not None
    assert cost.amount_usd == pytest.approx(0.5 * 2.0)
    assert [model.model for model in cost.models] == ["Mistral Large"]
    assert start.minus(later) == GoalSpend()


def test_at_least_keeps_the_larger_of_each_count() -> None:
    small = _meter_spend(("root", _usage(100_000), OPUS))
    large = _meter_spend(("root", _usage(200_000), OPUS))

    assert small.at_least(large) == large
    assert large.at_least(small) == large
