"""Clicking a denied tool call unfolds its denial reason while keeping the Denied verb."""

from __future__ import annotations

from e2e.app_server.events import (
    assistant_msg,
    bash_failed,
    turn_completed,
    turn_started,
    user_msg,
)
from e2e.app_server.scenario import Timeline

_DENY_PROMPT = "run a denied command"
# The lone denied shell call sits on row 11, so clicking it unfolds its denial reason.
_EXPAND_DENIED = "\x1b[<0;1;11M\x1b[<0;1;11m"
_DENY_CMD = "echo nope > denied.txt"
_DENY_ERROR = "Tool execution denied by approval callback"

screen_contains = (f"Denied {_DENY_CMD}", f"Error: {_DENY_ERROR}")
screen_excludes = (f"Ran {_DENY_CMD}",)

timeline: Timeline = [
    f"{_DENY_PROMPT}\r",
    turn_started(),
    user_msg(_DENY_PROMPT),
    bash_failed(_DENY_CMD, _DENY_ERROR, code="tool_denied"),
    assistant_msg("The command was denied."),
    turn_completed(),
    _EXPAND_DENIED,
]
