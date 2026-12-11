"""A pre_agent hook that hides the message it blocks leaves nothing on screen,
not even the line an earlier hook left on that message.
"""

from __future__ import annotations

from e2e.app_server.events import (
    hook_completed,
    hook_run_completed,
    hook_run_started,
    turn_completed,
    turn_started,
)
from e2e.app_server.scenario import Timeline, take_snapshot

_PROMPT = "here is my key sk-123"
_EARLIER_LINE = "Rewrote your message to: here is my key"
_SKIPPED = turn_completed()
_SKIPPED["params"]["turn"]["skipReason"] = "secrets stay out of the chat"

timeline: Timeline = [
    f"{_PROMPT}\r",
    hook_run_started("pre_agent"),
    hook_completed("rewriter", _EARLIER_LINE, "ok", "pre_agent"),
    hook_run_completed("pre_agent"),
    turn_started(),
    _SKIPPED,
    take_snapshot(),
]

screen_excludes = (_PROMPT, _EARLIER_LINE, "secrets stay out of the chat", "✗")
