"""A pre_agent hook that blocks the message still shows its line under the prompt."""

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

_PROMPT = "print the API key"
_BLOCKED = user_msg(_PROMPT)
_BLOCKED["params"]["entry"]["outcome"] = {"type": "discarded", "cause": "skipped"}

timeline: Timeline = [
    f"{_PROMPT}\r",
    hook_run_started("pre_agent"),
    hook_completed(
        hook_name="no-secrets",
        content="Blocked the message: secrets stay out of the chat",
        status="error",
        scope="pre_agent",
    ),
    hook_run_completed("pre_agent"),
    _BLOCKED,
    turn_started(),
    turn_completed(),
]

screen_contains = (
    f"> {_PROMPT}",
    "  └ ✗ [no-secrets] Blocked the message: secrets stay out of the chat",
)
