from __future__ import annotations

import json
from pathlib import Path

import pytest

from vibe.app_server._goal_cost import GoalSpend, ModelSpend
from vibe.app_server._goal_state import create_goal
from vibe.app_server._goal_store import (
    GOAL_FILENAME,
    GoalAccounting,
    UnifiedGoalStore,
    read_stored_goal,
)
from vibe.app_server.models import GoalBudget, GoalStatus


def test_a_goal_with_a_non_ascii_objective_reads_back(tmp_path: Path) -> None:
    """*Prepare*: A goal whose objective is not ASCII, saved as UTF-8.
    *Do*: Read it back without a live store, as session listings do.
    *Assert*: It reads, whatever the locale's codec.
    """
    # Prepare
    goal = create_goal(
        "Traduire « café » en 日本語 ✓", token_budget=None, max_budget=None, now_ms=1
    )
    path = tmp_path / GOAL_FILENAME
    path.write_bytes(
        (
            '{"format": "vibe.goal/v1", "goal": '
            + goal.model_dump_json(by_alias=True)
            + "}"
        ).encode()
    )

    # Do
    stored = read_stored_goal(path)

    # Assert
    assert stored == goal


@pytest.mark.asyncio
async def test_a_goal_saved_by_a_newer_build_still_restores(tmp_path: Path) -> None:
    """*Prepare*: A ``goal.json`` whose goal carries a field this build does not
    know, as a newer build may write.
    *Do*: Restore it in a store, and read it as a listing does.
    *Assert*: Both read the goal; the unknown field is dropped.
    """
    # Prepare
    goal = create_goal("Ship it", token_budget=None, max_budget=None, now_ms=1)
    saved = {**goal.model_dump(mode="json", by_alias=True), "futureField": 7}
    path = tmp_path / GOAL_FILENAME
    path.write_text(json.dumps({"format": "vibe.goal/v1", "goal": saved}))
    store = UnifiedGoalStore(path, persistent=lambda: True)

    # Do
    await store.restore()
    listed = read_stored_goal(path)

    # Assert
    assert store.goal == goal
    assert listed == goal


@pytest.mark.asyncio
async def test_a_goal_s_cost_comes_back_from_its_saved_spend(tmp_path: Path) -> None:
    """*Prepare*: A goal with a cost, saved with its accounting.
    *Do*: Restore it in a new store, and read it as a listing does.
    *Assert*: The file keeps the spend, not the cost; both reads show the cost.
    """
    # Prepare
    spend = GoalSpend(models={"Opus": ModelSpend(amount_usd=1.25, priced_tokens=10)})
    goal = create_goal("Ship it", token_budget=None, max_budget=None, now_ms=1)
    goal = goal.model_copy(update={"cost": spend.cost()})
    path = tmp_path / GOAL_FILENAME
    await UnifiedGoalStore(path, persistent=lambda: True).replace(
        goal, GoalAccounting(spend=spend)
    )
    store = UnifiedGoalStore(path, persistent=lambda: True)

    # Do
    await store.restore()
    listed = read_stored_goal(path)

    # Assert
    assert "cost" not in json.loads(path.read_text())["goal"]
    assert store.goal == goal
    assert listed == goal


@pytest.mark.asyncio
async def test_a_goal_an_older_build_stopped_names_its_budget(tmp_path: Path) -> None:
    """*Prepare*: A ``goal.json`` an older build wrote for a goal its token
    budget stopped, without the budget it reached.
    *Do*: Restore it.
    *Assert*: The goal names the token budget.
    """
    # Prepare
    goal = create_goal("Ship it", token_budget=100, max_budget=None, now_ms=1)
    goal = goal.model_copy(
        update={"status": GoalStatus.BUDGET_LIMITED, "tokens_used": 150}
    )
    path = tmp_path / GOAL_FILENAME
    path.write_text(
        json.dumps({
            "format": "vibe.goal/v1",
            "goal": goal.model_dump(mode="json", by_alias=True),
        })
    )
    store = UnifiedGoalStore(path, persistent=lambda: True)

    # Do
    await store.restore()

    # Assert
    assert store.goal is not None
    assert store.goal.reached_budget is GoalBudget.TOKEN


@pytest.mark.asyncio
async def test_a_goal_an_older_build_stopped_mid_turn_names_its_token_budget(
    tmp_path: Path,
) -> None:
    """*Prepare*: A ``goal.json`` an older build wrote for a goal its token
    budget stopped mid-turn: its counters do not hold that turn yet.
    *Do*: Restore it.
    *Assert*: The goal names the token budget, the only one that build had.
    """
    # Prepare
    goal = create_goal("Ship it", token_budget=100, max_budget=None, now_ms=1)
    goal = goal.model_copy(
        update={"status": GoalStatus.BUDGET_LIMITED, "tokens_used": 40}
    )
    path = tmp_path / GOAL_FILENAME
    path.write_text(
        json.dumps({
            "format": "vibe.goal/v1",
            "goal": goal.model_dump(mode="json", by_alias=True),
        })
    )
    store = UnifiedGoalStore(path, persistent=lambda: True)

    # Do
    await store.restore()

    # Assert
    assert store.goal is not None
    assert store.goal.reached_budget is GoalBudget.TOKEN


@pytest.mark.asyncio
async def test_a_goal_saved_before_costs_restores_without_one(tmp_path: Path) -> None:
    """*Prepare*: A ``goal.json`` an older build wrote: no spend, no cost.
    *Do*: Restore it.
    *Assert*: The goal reads, without a cost.
    """
    # Prepare
    goal = create_goal("Ship it", token_budget=None, max_budget=None, now_ms=1)
    path = tmp_path / GOAL_FILENAME
    path.write_text(
        json.dumps({
            "format": "vibe.goal/v1",
            "goal": goal.model_dump(mode="json", by_alias=True),
            "accounting": {"turns": {}, "charged_turn_ids": ["t-1"]},
        })
    )
    store = UnifiedGoalStore(path, persistent=lambda: True)

    # Do
    await store.restore()

    # Assert
    assert store.goal == goal
    assert store.goal is not None and store.goal.cost is None
