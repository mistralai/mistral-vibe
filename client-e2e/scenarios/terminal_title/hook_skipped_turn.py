"""A prompt a pre_agent hook blocks settles idle: no Task Complete title in the background."""

from __future__ import annotations

from e2e.app_server.events import (
    hook_completed,
    hook_run_completed,
    hook_run_started,
    turn_completed,
    turn_started,
    user_msg,
)
from e2e.app_server.scenario import Timeline

_SKIPPED = turn_completed()
_SKIPPED["params"]["turn"]["skipReason"] = "Blocked by policy"

timeline: Timeline = [
    "\x1b[O\x1b[C",
    "hi\r",
    hook_run_started("pre_agent"),
    hook_completed(
        hook_name="policy",
        content="Blocked by policy",
        status="error",
        scope="pre_agent",
    ),
    hook_run_completed("pre_agent"),
    user_msg("hi"),
    turn_started(),
    _SKIPPED,
    {"release": 7},
]

expected_titles = ("Vibe", "Vibe", ">> Vibe", "Vibe")
