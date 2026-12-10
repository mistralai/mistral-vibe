"""A prompt a pre_agent hook blocks and hides settles idle: no Task Complete title in the background."""

from __future__ import annotations

from e2e.app_server.events import (
    hook_run_completed,
    hook_run_started,
    turn_completed,
    turn_started,
)
from e2e.app_server.scenario import Timeline

_SKIPPED = turn_completed()
_SKIPPED["params"]["turn"]["skipReason"] = "secrets stay out of the chat"

timeline: Timeline = [
    "\x1b[O\x1b[C",
    "hi\r",
    hook_run_started("pre_agent"),
    hook_run_completed("pre_agent"),
    turn_started(),
    _SKIPPED,
    {"release": 5},
]

expected_titles = ("Vibe", "Vibe", ">> Vibe", "Vibe")
