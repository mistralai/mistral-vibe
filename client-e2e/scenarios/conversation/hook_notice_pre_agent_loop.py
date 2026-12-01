"""A loop prompt rebuilt from history keeps its pre_agent hook lines inside its border."""

from __future__ import annotations

from e2e.app_server.events import (
    assistant_msg,
    hook_completed,
    hook_run_completed,
    hook_run_started,
    live_snapshot,
    scheduled_loop_fired,
    turn_completed,
    turn_started,
    user_msg,
)
from e2e.app_server.scenario import Timeline, take_snapshot

env = {"TZ": "UTC"}

_PROMPT = "PR watch: https://github.com/mistralai/dashboard/pull/82236\nCheck the PR."

_run = [
    hook_run_started("pre_agent"),
    hook_completed(
        hook_name="context",
        content="Added the PR checks",
        status="ok",
        scope="pre_agent",
    ),
    hook_completed(
        hook_name="pr-watch-gate",
        content="Could not obtain a complete PR snapshot",
        status="warning",
        scope="pre_agent",
    ),
    hook_run_completed("pre_agent"),
]
_prompt = user_msg(_PROMPT, entry_id="prompt")
_fired = scheduled_loop_fired("Loop `1a2b3c4d` fired", "1a2b3c4d")
_answer = assistant_msg("Nothing new on the PR.", entry_id="answer")

# History lists the hook run before the prompt, as the server records it.
timeline: Timeline = [
    "PR watch\r",
    *_run,
    _prompt,
    turn_started(),
    _fired,
    _answer,
    turn_completed(),
    live_snapshot(*_run, _prompt, _fired, _answer),
    take_snapshot(),
    "\x0f",
]

# Collapsed (snapshot), the title alone; unfolded by Ctrl+O, the hook lines sit between the
# instructions and the loop line.
screen_contains = (
    "⏷ PR watch: https://github.com/mistralai/dashboard/pull/82236\n"
    "│ Check the PR.\n"
    "┝ ✓ [context] Added the PR checks\n"
    "┝ ⚠ [pr-watch-gate] Could not obtain a complete PR snapshot\n"
    "└ loop 1a2b3c4d - ",
)
