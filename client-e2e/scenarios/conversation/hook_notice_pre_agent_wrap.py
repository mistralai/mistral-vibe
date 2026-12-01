"""A long pre_agent hook line wraps under its own text, not one cell past it."""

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
from e2e.app_server.scenario import Timeline

_PROMPT = "say long"
_SENTENCE = "This warning is deliberately long to check wrapping under the connector."

timeline: Timeline = [
    f"{_PROMPT}\r",
    hook_run_started("pre_agent"),
    hook_completed(
        hook_name="qa-gate",
        content=" ".join([_SENTENCE] * 3),
        status="warning",
        scope="pre_agent",
    ),
    hook_run_completed("pre_agent"),
    user_msg(_PROMPT),
    turn_started(),
    assistant_msg("Long."),
    turn_completed(),
]

# Continuation rows start under `[`, the hook text's first cell.
screen_contains = (
    "\n  └ ⚠ [qa-gate] This warning is deliberately long",
    "\n      long to check wrapping under the connector.",
    "\n      connector.\n",
)
