"""A pre_agent hook line hangs under the prompt it ran on, above the separator."""

from __future__ import annotations

from e2e.app_server.events import (
    assistant_msg,
    hook_completed,
    hook_run_completed,
    hook_run_started,
    turn_completed,
    turn_started,
    user_msg,
)
from e2e.app_server.scenario import Timeline, take_snapshot

_PROMPT = "check the PR"

# The server runs the hooks before it records the prompt they may rewrite.
timeline: Timeline = [
    f"{_PROMPT}\r",
    hook_run_started("pre_agent"),
    hook_completed(
        hook_name="pr-watch-gate",
        content="Could not obtain a complete PR snapshot",
        status="warning",
        scope="pre_agent",
    ),
    hook_run_completed("pre_agent"),
    user_msg(_PROMPT),
    turn_started(),
    assistant_msg("The PR is green."),
    turn_completed(),
    take_snapshot(),
]

screen_contains = (
    f"> {_PROMPT}",
    "  └ ⚠ [pr-watch-gate] Could not obtain a complete PR snapshot",
)
