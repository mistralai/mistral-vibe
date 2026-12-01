"""A hidden turn its pre_agent hook blocked keeps its line out of the next prompt."""

from __future__ import annotations

from e2e.app_server.events import (
    assistant_msg,
    hook_completed,
    hook_run_completed,
    hook_run_started,
    in_turn,
    turn_completed,
    turn_started,
    user_msg,
)
from e2e.app_server.scenario import Timeline

_PROMPT = "check the PR"
_HIDDEN = "turn-hidden"
_OWN = "turn-own"

# While the prompt is sent, a turn the host started with no visible prompt, such
# as a loop tick, records only its hook run.
timeline: Timeline = [
    f"{_PROMPT}\r",
    in_turn(hook_run_started("pre_agent"), _HIDDEN),
    in_turn(
        hook_completed(
            hook_name="qa-gate",
            content="Blocked the scheduled tick",
            status="error",
            scope="pre_agent",
        ),
        _HIDDEN,
    ),
    in_turn(hook_run_completed("pre_agent"), _HIDDEN),
    in_turn(hook_run_started("pre_agent"), _OWN),
    in_turn(
        hook_completed(
            hook_name="context",
            content="Added the PR checks",
            status="ok",
            scope="pre_agent",
        ),
        _OWN,
    ),
    in_turn(hook_run_completed("pre_agent"), _OWN),
    in_turn(user_msg(_PROMPT), _OWN),
    in_turn(turn_started(), _OWN),
    in_turn(assistant_msg("The PR is green."), _OWN),
    in_turn(turn_completed(), _OWN),
]

screen_contains = (
    "✗ [qa-gate] Blocked the scheduled tick",
    f"> {_PROMPT}\n  └ ✓ [context] Added the PR checks",
)
screen_excludes = ("┝ ✗ [qa-gate]", "└ ✗ [qa-gate]")
