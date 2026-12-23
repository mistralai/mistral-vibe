"""The transcript notices that show where a goal changed or worked.

Pure: given a change, return the notice to record, if any. The notice text is
for clients without a dedicated rendering; ``GoalNoticeDetail`` carries the
structured fields.
"""

from __future__ import annotations

from dataclasses import dataclass, replace

from vibe.app_server._goal_engine import STREAK_LIMIT
from vibe.app_server._goal_state import budget_name
from vibe.app_server.models import (
    GoalNoticeDetail,
    GoalNoticeEvent,
    GoalStatus,
    GoalStatusReason,
    PublicGoal,
)

__all__ = [
    "GOAL_CONTINUATION_ID_PREFIX",
    "MODEL_GOAL_SET_ID_PREFIX",
    "GoalNotice",
    "change_notice",
    "continuation_notice",
    "made_in_turn",
    "with_block_cause",
    "with_turn_failure",
]

# The id of a continuation's hidden message, and of its notice, starts so.
GOAL_CONTINUATION_ID_PREFIX = "goal-continuation-"
# The id of the "set" notice of a goal the model created starts so: a rewind
# goes back before the user's message that asked for it, not to the notice.
MODEL_GOAL_SET_ID_PREFIX = "goal-notice-model-"

# The turn error quoted in a notice: enough to name the cause, a row or two.
MAX_NOTICE_ERROR_CHARS = 300


@dataclass(frozen=True, slots=True)
class GoalNotice:
    message: str
    detail: GoalNoticeDetail
    level: str = "info"
    # The history entry id to record it under; a fresh one when unset.
    entry_id: str | None = None


_USER_EVENTS: dict[str, GoalNoticeEvent] = {
    "set": "set",
    "edit": "edited",
    "pause": "paused",
    "resume": "resumed",
    "clear": "cleared",
}

# Stops the transcript shows whoever caused them: the user sees why work ended.
_STOP_EVENTS: dict[GoalStatus, GoalNoticeEvent] = {
    GoalStatus.COMPLETE: "completed",
    GoalStatus.BLOCKED: "blocked",
    GoalStatus.BUDGET_LIMITED: "budget_limited",
    GoalStatus.USAGE_LIMITED: "usage_limited",
}

# Pauses the transcript shows when they are not the user's own action.
_PAUSE_EVENTS: dict[GoalStatusReason | None, GoalNoticeEvent] = {
    GoalStatusReason.INTERRUPTED: "interrupted",
    GoalStatusReason.MODEL: "paused",
}

_MESSAGES: dict[GoalNoticeEvent, str] = {
    "set": "Goal set",
    "edited": "Goal edited",
    "paused": "Goal paused",
    "resumed": "Goal resumed",
    "cleared": "Goal cleared",
    "continued": "Working on the goal",
    "completed": "Goal complete",
    "blocked": "Goal blocked",
    "budget_limited": "Goal stopped: budget reached",
    "usage_limited": "Goal stopped: out of usage",
    "interrupted": "Goal paused: turn interrupted",
}

# Why a goal was blocked, after its title. A failed turn says it with the
# turn's error instead (``with_turn_failure``, ``with_block_cause``).
_BLOCK_REASONS: dict[GoalStatusReason, str] = {
    GoalStatusReason.NO_PROGRESS: (
        f"the last {STREAK_LIMIT} automatic turns ended without an answer or a "
        "tool call. Run /goal resume to continue."
    ),
    GoalStatusReason.TOOL_FAILURES: (
        f"every tool call failed in the last {STREAK_LIMIT} automatic turns. "
        "Run /goal resume to try again."
    ),
    GoalStatusReason.MODEL: "the agent marked it blocked. Run /goal resume to continue.",
}


def change_notice(
    action: str | None, previous: PublicGoal | None, goal: PublicGoal | None
) -> GoalNotice | None:
    """The notice for one committed change.

    ``action`` names a user action (``set``, ``edit``, ``pause``, ``resume``,
    ``clear``); ``None`` is any other change, which shows only when it stops
    the goal.
    """
    if action is not None:
        event = _USER_EVENTS.get(action)
        subject = goal if goal is not None else previous
        if event is None or subject is None:
            return None
        objective_changed = goal is not None and (
            event == "set"
            or (previous is not None and previous.objective != goal.objective)
        )
        return _notice(event, subject, objective=objective_changed)
    if goal is None or previous is None or goal.goal_id != previous.goal_id:
        return None
    if goal.status is previous.status:
        return None
    if goal.status is GoalStatus.PAUSED:
        # Paused by an interrupted turn, or by the model as the user asked in
        # the conversation; the user's own pause is an action above.
        event = _PAUSE_EVENTS.get(goal.status_reason)
        return None if event is None else _notice(event, goal)
    event = _STOP_EVENTS.get(goal.status)
    # A complete goal leaves the session, so its notice is what recalls it.
    return (
        None if event is None else _notice(event, goal, objective=event == "completed")
    )


def with_turn_failure(
    notice: GoalNotice, error: str | None, *, retryable: bool
) -> GoalNotice:
    """``notice`` saying which turn error stopped the goal, and what to do next.

    An error the same request meets again (an oversized image in the history,
    a context too long) fails a resumed goal straight away, so the notice
    points away from resuming.
    """
    reason = _bounded(error)
    advice = (
        "Run /goal resume to try again."
        if retryable
        else "Resuming would fail the same way: /rewind to before the turn "
        "that caused it, or start a new session."
    )
    cause = f": the turn failed: {reason}" if reason else ": the turn failed"
    return replace(
        notice,
        message=f"{notice.message}{cause}. {advice}",
        detail=notice.detail.model_copy(update={"error": reason or None}),
    )


def with_block_cause(notice: GoalNotice, cause: str) -> GoalNotice:
    """``notice`` saying, in the server's words, why the goal cannot go on."""
    reason = _bounded(cause)
    return replace(
        notice,
        message=f"{notice.message}: {reason}",
        detail=notice.detail.model_copy(update={"error": reason or None}),
    )


def _bounded(text: str | None) -> str:
    reason = " ".join((text or "").split())
    if len(reason) > MAX_NOTICE_ERROR_CHARS:
        reason = f"{reason[: MAX_NOTICE_ERROR_CHARS - 1]}…"
    return reason


def made_in_turn(notice: GoalNotice, turn_id: str | None) -> GoalNotice:
    """``notice`` naming the turn whose tool call made the change.

    Only the detail names it: the notice is still recorded without a turn, so
    the history keeps placing it by its time, inside that turn.
    """
    if turn_id is None:
        return notice
    return replace(notice, detail=notice.detail.model_copy(update={"turn_id": turn_id}))


def continuation_notice(goal: PublicGoal, number: int) -> GoalNotice:
    return _notice("continued", goal, continuation=number)


def _notice(
    event: GoalNoticeEvent,
    goal: PublicGoal,
    *,
    objective: bool = False,
    continuation: int | None = None,
) -> GoalNotice:
    message = _MESSAGES[event]
    if event == "budget_limited":
        message = f"Goal stopped: {budget_name(goal.reached_budget)} reached"
    block_reason = (
        _BLOCK_REASONS.get(goal.status_reason)
        if event == "blocked" and goal.status_reason is not None
        else None
    )
    if block_reason is not None:
        message = f"{message}: {block_reason}"
    if objective:
        message = f"{message}: {goal.objective}"
    level = "warning" if event in {"blocked", "usage_limited"} else "info"
    # Clients show a blocked notice's reason only when ``error`` is set.
    return GoalNotice(
        message=message,
        level=level,
        detail=GoalNoticeDetail(
            event=event,
            goal_id=goal.goal_id,
            objective=goal.objective if objective else None,
            status=goal.status,
            status_reason=goal.status_reason,
            continuation=continuation,
            tokens_used=goal.tokens_used,
            token_budget=goal.token_budget,
            time_used_seconds=goal.time_used_seconds,
            cost=goal.cost,
            cost_budget_usd=goal.cost_budget_usd,
            reached_budget=goal.reached_budget,
            error=block_reason,
        ),
    )
