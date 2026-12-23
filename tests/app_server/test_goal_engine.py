from __future__ import annotations

import pytest

from vibe.app_server._goal_cost import GoalSpend, ModelSpend
from vibe.app_server._goal_engine import (
    STREAK_LIMIT,
    TurnEnd,
    TurnOrigin,
    TurnOutcome,
    bind_turn,
    budget_reached_note,
    continuation_message,
    count_tools,
    end_turn,
    observe_usage,
    settle_abandoned_turns,
    user_action_note,
    with_running_turns,
)
from vibe.app_server._goal_state import create_goal
from vibe.app_server._goal_store import GoalAccounting, GoalTurn
from vibe.app_server.models import (
    GoalBudget,
    GoalStatus,
    GoalStatusReason,
    PublicGoal,
    TurnErrorCode,
)


def _goal(
    *, budget: int | None = None, status: GoalStatus = GoalStatus.ACTIVE
) -> PublicGoal:
    goal = create_goal(
        "Ship <it> & test", token_budget=budget, max_budget=None, now_ms=0
    )
    return goal.model_copy(update={"status": status})


def _end(
    turn_id: str = "t-1",
    *,
    origin: TurnOrigin = TurnOrigin.CONTINUATION,
    outcome: TurnOutcome = TurnOutcome.COMPLETED,
    error_code: str | None = None,
    tool_calls: int = 1,
    succeeded: int = 1,
    failed: int = 0,
    wrote_text: bool = False,
) -> TurnEnd:
    return TurnEnd(
        turn_id=turn_id,
        origin=origin,
        outcome=outcome,
        error_code=error_code,
        tool_calls=tool_calls,
        succeeded_tool_calls=succeeded,
        failed_tool_calls=failed,
        wrote_text=wrote_text,
    )


def _run_turn(
    goal: PublicGoal,
    accounting: GoalAccounting,
    end: TurnEnd,
    *,
    tokens: int = 100,
    time_ms: int = 2_000,
) -> tuple[PublicGoal | None, GoalAccounting]:
    accounting = bind_turn(goal, accounting, turn_id=end.turn_id, origin=end.origin)
    effects = observe_usage(
        goal, accounting, turn_id=end.turn_id, turn_tokens=tokens, turn_time_ms=time_ms
    )
    effects = end_turn(effects.goal, effects.accounting, end, now_ms=1)
    return effects.goal, effects.accounting


def test_a_continuation_is_charged_once() -> None:
    # Prepare
    goal, accounting = _goal(), GoalAccounting()

    # Do
    charged, accounting = _run_turn(goal, accounting, _end())
    assert charged is not None
    replayed = end_turn(charged, accounting, _end(), now_ms=2)

    # Assert
    assert (charged.tokens_used, charged.time_used_seconds) == (100, 2)
    assert accounting.continuations == 1
    assert replayed.goal == charged


@pytest.mark.parametrize("origin", [TurnOrigin.LOOP, TurnOrigin.SUBSCRIPTION])
def test_loop_and_auto_fix_turns_are_never_charged(origin: TurnOrigin) -> None:
    # Do
    charged, accounting = _run_turn(_goal(), GoalAccounting(), _end(origin=origin))

    # Assert
    assert charged is not None
    assert charged.tokens_used == 0
    assert accounting.continuations == 0


def test_a_user_turn_is_charged_and_resets_the_breakers() -> None:
    # Prepare
    accounting = GoalAccounting(no_progress_streak=2, failure_streak=2)

    # Do
    charged, accounting = _run_turn(
        _goal(), accounting, _end(origin=TurnOrigin.USER, tool_calls=0, succeeded=0)
    )

    # Assert
    assert charged is not None
    assert charged.tokens_used == 100
    assert (accounting.no_progress_streak, accounting.failure_streak) == (0, 0)


def test_reaching_the_budget_mid_turn_stops_the_goal() -> None:
    # Prepare
    goal = _goal(budget=150)
    accounting = bind_turn(
        goal, GoalAccounting(), turn_id="t-1", origin=TurnOrigin.CONTINUATION
    )

    # Do
    early = observe_usage(
        goal, accounting, turn_id="t-1", turn_tokens=100, turn_time_ms=0
    )
    late = observe_usage(
        early.goal, early.accounting, turn_id="t-1", turn_tokens=200, turn_time_ms=0
    )
    ended = end_turn(late.goal, late.accounting, _end(), now_ms=1)

    # Assert
    assert early.goal is not None
    assert early.goal.status is GoalStatus.ACTIVE
    assert late.goal is not None
    assert late.goal.status is GoalStatus.BUDGET_LIMITED
    assert ended.goal is not None
    assert ended.goal.tokens_used == 200
    assert ended.goal.status is GoalStatus.BUDGET_LIMITED


def test_reaching_the_cost_budget_mid_turn_stops_the_goal() -> None:
    # Prepare
    goal = _goal().model_copy(update={"cost_budget_usd": 0.5})
    accounting = bind_turn(
        goal, GoalAccounting(), turn_id="t-1", origin=TurnOrigin.CONTINUATION
    )

    # Do
    early = observe_usage(
        goal,
        accounting,
        turn_id="t-1",
        turn_tokens=100,
        turn_time_ms=0,
        turn_spend=_spend("Large", 0.3),
    )
    late = observe_usage(
        early.goal,
        early.accounting,
        turn_id="t-1",
        turn_tokens=200,
        turn_time_ms=0,
        turn_spend=_spend("Large", 0.6),
    )
    ended = end_turn(late.goal, late.accounting, _end(), now_ms=1)

    # Assert
    assert early.goal is not None
    assert early.goal.status is GoalStatus.ACTIVE
    assert late.goal is not None
    assert late.goal.status is GoalStatus.BUDGET_LIMITED
    assert ended.goal is not None
    assert ended.goal.cost is not None
    assert ended.goal.cost.amount_usd == pytest.approx(0.6)
    assert ended.goal.status is GoalStatus.BUDGET_LIMITED


def test_the_continuation_message_reports_the_cost_budget() -> None:
    # Prepare
    goal = _goal().model_copy(update={"cost_budget_usd": 2.0})

    # Do
    message = continuation_message(goal)

    # Assert
    assert "about $0.00 of the $2.00 cost budget spent" in message


def test_three_empty_continuations_block_the_goal() -> None:
    # Prepare
    goal: PublicGoal | None = _goal()
    accounting = GoalAccounting()

    # Do
    for index in range(STREAK_LIMIT):
        assert goal is not None
        goal, accounting = _run_turn(
            goal, accounting, _end(f"t-{index}", tool_calls=0, succeeded=0)
        )

    # Assert
    assert goal is not None
    assert goal.status is GoalStatus.BLOCKED
    assert goal.status_reason is GoalStatusReason.NO_PROGRESS


def test_continuations_that_only_write_text_keep_the_goal_active() -> None:
    # Prepare
    goal: PublicGoal | None = _goal()
    accounting = GoalAccounting(no_progress_streak=STREAK_LIMIT - 1)

    # Do
    for index in range(STREAK_LIMIT + 1):
        assert goal is not None
        goal, accounting = _run_turn(
            goal,
            accounting,
            _end(f"t-{index}", tool_calls=0, succeeded=0, wrote_text=True),
        )

    # Assert
    assert goal is not None
    assert goal.status is GoalStatus.ACTIVE
    assert accounting.no_progress_streak == 0


def test_interrupted_continuations_do_not_trip_the_breakers() -> None:
    # Prepare
    goal: PublicGoal | None = _goal()
    accounting = GoalAccounting()

    # Do
    for index in range(STREAK_LIMIT):
        assert goal is not None
        goal, accounting = _run_turn(
            goal,
            accounting,
            _end(
                f"t-{index}", outcome=TurnOutcome.INTERRUPTED, tool_calls=0, succeeded=0
            ),
        )

    # Assert
    assert goal is not None
    assert goal.status is GoalStatus.ACTIVE
    assert accounting.no_progress_streak == 0
    assert accounting.failure_streak == 0


def test_three_continuations_with_only_failed_tools_block_the_goal() -> None:
    # Prepare
    goal: PublicGoal | None = _goal()
    accounting = GoalAccounting()

    # Do
    for index in range(STREAK_LIMIT):
        assert goal is not None
        goal, accounting = _run_turn(
            goal, accounting, _end(f"t-{index}", tool_calls=2, succeeded=0, failed=2)
        )

    # Assert
    assert goal is not None
    assert goal.status_reason is GoalStatusReason.TOOL_FAILURES


@pytest.mark.parametrize("origin", [TurnOrigin.LOOP, TurnOrigin.SUBSCRIPTION])
def test_a_loop_or_auto_fix_turn_neither_counts_nor_resets_the_breakers(
    origin: TurnOrigin,
) -> None:
    # Prepare
    accounting = GoalAccounting(no_progress_streak=2)

    # Do
    _goal_after, accounting = _run_turn(
        _goal(), accounting, _end(origin=origin, tool_calls=0, succeeded=0)
    )

    # Assert
    assert accounting.no_progress_streak == 2


@pytest.mark.parametrize(
    ("outcome", "error_code", "status", "reason"),
    [
        (
            TurnOutcome.INTERRUPTED_BY_USER,
            None,
            GoalStatus.PAUSED,
            GoalStatusReason.INTERRUPTED,
        ),
        (
            TurnOutcome.FAILED,
            TurnErrorCode.USAGE_LIMIT.value,
            GoalStatus.USAGE_LIMITED,
            None,
        ),
        (
            TurnOutcome.FAILED,
            TurnErrorCode.BACKEND_ERROR.value,
            GoalStatus.BLOCKED,
            GoalStatusReason.TURN_FAILED,
        ),
        (TurnOutcome.INTERRUPTED, None, GoalStatus.ACTIVE, None),
    ],
)
def test_how_a_turn_ends_decides_the_goal_status(
    outcome: TurnOutcome,
    error_code: str | None,
    status: GoalStatus,
    reason: GoalStatusReason | None,
) -> None:
    # Do
    goal, _accounting = _run_turn(
        _goal(),
        GoalAccounting(),
        _end(origin=TurnOrigin.USER, outcome=outcome, error_code=error_code),
    )

    # Assert
    assert goal is not None
    assert goal.status is status
    assert goal.status_reason is reason


def test_a_turn_bound_to_a_replaced_goal_is_not_charged_to_the_new_one() -> None:
    # Prepare
    old = _goal()
    accounting = bind_turn(
        old, GoalAccounting(), turn_id="t-1", origin=TurnOrigin.CONTINUATION
    )
    new = _goal()

    # Do
    effects = observe_usage(
        new, accounting, turn_id="t-1", turn_tokens=500, turn_time_ms=0
    )
    ended = end_turn(effects.goal, effects.accounting, _end(), now_ms=1)

    # Assert
    assert ended.goal == new
    assert "t-1" not in ended.accounting.turns


def test_the_continuation_message_escapes_the_objective() -> None:
    # Do
    message = continuation_message(_goal(budget=1000))

    # Assert
    assert "Ship &lt;it&gt; &amp; test" in message
    assert "<it>" not in message
    assert "1000 remaining" in message


def test_the_continuation_message_keeps_the_full_objective_and_the_block_rule() -> None:
    # Do
    message = continuation_message(_goal(budget=1000))

    # Assert
    assert "Keep the full objective" in message
    assert "for 3 goal turns in a row" in message
    assert "would benefit from clarification" in message


def test_the_budget_note_asks_the_turn_to_wrap_up() -> None:
    # Prepare
    goal = _goal(budget=1000).model_copy(
        update={
            "tokens_used": 1200,
            "status": GoalStatus.BUDGET_LIMITED,
            "reached_budget": GoalBudget.TOKEN,
        }
    )

    # Do
    note = budget_reached_note(goal)

    # Assert
    assert "reached its token budget (1200 of 1000 tokens used" in note
    assert "do not start new work for it" in note
    assert "ignore this note" in note
    assert "Ship &lt;it&gt; &amp; test" in note


def test_a_new_objective_note_replaces_the_previous_one() -> None:
    # Prepare
    goal = _goal(budget=1000)
    edited = goal.model_copy(
        update={
            "objective": "Port <it>",
            "objective_revision": goal.objective_revision + 1,
        }
    )

    # Do
    note = user_action_note("edit", goal, edited) or ""

    # Assert
    assert "(now revision 2). The objective below replaces the previous one." in note
    assert "<goal_objective>\nPort &lt;it&gt;\n</goal_objective>" in note
    assert "1000 remaining" in note
    assert "only served the previous objective" in note


def test_a_new_objective_note_for_a_running_turn_asks_it_to_end() -> None:
    # Prepare
    goal = _goal()
    edited = goal.model_copy(
        update={"objective": "Other", "objective_revision": goal.objective_revision + 1}
    )

    # Do
    note = user_action_note("edit", goal, edited, in_turn=True) or ""

    # Assert
    assert "The objective below replaces the previous one." in note
    assert "If this turn started before this change" in note
    assert "end it: it cannot complete the goal" in note
    assert "If you read this at the start of a turn" in note
    assert "Adjust your current work" not in note


def test_goal_tools_and_refused_calls_are_not_progress() -> None:
    # Do
    counts = count_tools(
        [("get_goal", "completed"), ("bash", "skipped"), ("bash", "failed")],
        ignored=frozenset({"get_goal"}),
    )

    # Assert
    assert counts == (2, 0, 1)


def test_user_action_notes_cover_each_action() -> None:
    # Prepare
    goal = _goal()
    edited = goal.model_copy(
        update={"objective": "Other", "objective_revision": goal.objective_revision + 1}
    )

    # Do / Assert
    assert "new session goal" in (user_action_note("set", None, goal) or "")
    assert "changed the goal objective" in (
        user_action_note("edit", goal, edited) or ""
    )
    assert "budget" in (user_action_note("edit", goal, goal) or "")
    assert "paused" in (user_action_note("pause", goal, goal) or "")
    assert "cleared" in (user_action_note("clear", goal, None) or "")


def test_turns_a_closed_session_left_running_are_charged_once_and_dropped() -> None:
    # Prepare
    goal = _goal()
    accounting = bind_turn(
        goal, GoalAccounting(), turn_id="t-1", origin=TurnOrigin.CONTINUATION
    )
    effects = observe_usage(
        goal, accounting, turn_id="t-1", turn_tokens=500, turn_time_ms=3_000
    )

    # Do
    settled, settled_accounting = settle_abandoned_turns(
        effects.goal, effects.accounting
    )
    again = settle_abandoned_turns(settled, settled_accounting)

    # Assert
    assert settled is not None
    assert settled.tokens_used == 500
    assert settled.time_used_seconds == 3
    assert settled_accounting.turns == {}
    assert again == (settled, settled_accounting)
    replayed = end_turn(settled, settled_accounting, _end(), now_ms=1)
    assert replayed.goal == settled


def test_short_turns_add_up_to_whole_seconds() -> None:
    # Prepare
    goal: PublicGoal | None = _goal()
    accounting = GoalAccounting()

    # Do
    for index in range(4):
        assert goal is not None
        goal, accounting = _run_turn(
            goal, accounting, _end(f"t-{index}"), tokens=10, time_ms=600
        )

    # Assert
    assert goal is not None
    assert goal.time_used_seconds == 2
    assert accounting.time_remainder_ms == 400


def _spend(model: str, amount: float | None, tokens: int = 1_000) -> GoalSpend:
    spend = (
        ModelSpend(unpriced_tokens=tokens)
        if amount is None
        else ModelSpend(amount_usd=amount, priced_tokens=tokens)
    )
    return GoalSpend(models={model: spend})


def _charge(
    goal: PublicGoal, accounting: GoalAccounting, turn_id: str, spend: GoalSpend
) -> tuple[PublicGoal, GoalAccounting]:
    accounting = bind_turn(
        goal, accounting, turn_id=turn_id, origin=TurnOrigin.CONTINUATION
    )
    effects = observe_usage(
        goal,
        accounting,
        turn_id=turn_id,
        turn_tokens=100,
        turn_time_ms=0,
        turn_spend=spend,
    )
    effects = end_turn(effects.goal, effects.accounting, _end(turn_id), now_ms=1)
    assert effects.goal is not None
    return effects.goal, effects.accounting


def test_a_turn_end_charges_its_cost_once() -> None:
    """*Prepare*: A goal turn that spent $1.50 on a priced model.
    *Do*: End it, then replay its end.
    *Assert*: The goal costs $1.50, not $3.
    """
    # Prepare
    goal, accounting = _goal(), GoalAccounting()

    # Do
    charged, accounting = _charge(goal, accounting, "t-1", _spend("Opus", 1.5))
    replayed = end_turn(charged, accounting, _end("t-1"), now_ms=2)

    # Assert
    assert charged.cost is not None
    assert charged.cost.amount_usd == pytest.approx(1.5)
    assert replayed.goal == charged


def test_unpriced_turns_show_no_cost_until_a_priced_one() -> None:
    """*Prepare*: A goal whose first turn used an unpriced model.
    *Do*: Charge it, then a turn on a priced model.
    *Assert*: No cost after the first; a partial cost naming both after the
    second.
    """
    # Prepare
    goal, accounting = _goal(), GoalAccounting()

    # Do
    first, accounting = _charge(goal, accounting, "t-1", _spend("GLM", None))
    second, accounting = _charge(first, accounting, "t-2", _spend("Opus", 0.75))

    # Assert
    assert first.cost is None
    assert second.cost is not None
    assert second.cost.is_partial
    assert second.cost.amount_usd == pytest.approx(0.75)
    assert [model.model for model in second.cost.models] == ["GLM", "Opus"]


def test_unpriced_turns_under_a_cost_budget_show_a_partial_zero_cost() -> None:
    """*Prepare*: A goal with a cost budget whose turns use an unpriced model.
    *Do*: Observe a running turn, then charge it.
    *Assert*: Both read a partial $0, not no cost at all.
    """
    # Prepare
    goal = _goal().model_copy(update={"cost_budget_usd": 1.0})
    accounting = bind_turn(
        goal, GoalAccounting(), turn_id="t-1", origin=TurnOrigin.CONTINUATION
    )

    # Do
    running = observe_usage(
        goal,
        accounting,
        turn_id="t-1",
        turn_tokens=100,
        turn_time_ms=0,
        turn_spend=_spend("GLM", None),
    )
    live = with_running_turns(running.goal, running.accounting)
    charged = end_turn(running.goal, running.accounting, _end("t-1"), now_ms=2).goal

    # Assert
    for current in (live, charged):
        assert current is not None
        assert current.cost is not None
        assert current.cost.is_partial
        assert current.cost.amount_usd == 0


def test_a_running_turn_s_cost_shows_live_and_never_twice() -> None:
    """*Prepare*: A goal with $1 charged and a running turn at $0.50.
    *Do*: Read the live goal, report a lower running spend, end the turn.
    *Assert*: The live cost is $1.50 throughout and stays so once charged.
    """
    # Prepare
    goal, accounting = _charge(_goal(), GoalAccounting(), "t-1", _spend("Opus", 1.0))
    accounting = bind_turn(
        goal, accounting, turn_id="t-2", origin=TurnOrigin.CONTINUATION
    )
    running = observe_usage(
        goal,
        accounting,
        turn_id="t-2",
        turn_tokens=50,
        turn_time_ms=0,
        turn_spend=_spend("Opus", 0.5),
    )

    # Do
    live = with_running_turns(running.goal, running.accounting)
    lower = observe_usage(
        running.goal,
        running.accounting,
        turn_id="t-2",
        turn_tokens=50,
        turn_time_ms=0,
        turn_spend=_spend("Opus", 0.1, tokens=10),
    )
    ended = end_turn(lower.goal, lower.accounting, _end("t-2"), now_ms=2)

    # Assert
    assert live is not None and live.cost is not None
    assert live.cost.amount_usd == pytest.approx(1.5)
    assert ended.goal is not None and ended.goal.cost is not None
    assert ended.goal.cost.amount_usd == pytest.approx(1.5)


def test_an_abandoned_turn_s_cost_is_charged_on_restore() -> None:
    # Prepare
    goal = _goal()
    accounting = GoalAccounting(
        turns={
            "t-1": GoalTurn(
                goal_id=goal.goal_id,
                objective_revision=1,
                tokens=100,
                spend=_spend("Opus", 2.0),
            )
        }
    )

    # Do
    settled, accounting = settle_abandoned_turns(goal, accounting)

    # Assert
    assert settled is not None and settled.cost is not None
    assert settled.cost.amount_usd == pytest.approx(2.0)
    assert accounting.spend == _spend("Opus", 2.0)
    assert not accounting.turns
