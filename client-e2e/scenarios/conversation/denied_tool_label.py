"""A collapsed denied tool call shows Denied without its reason while other failures keep Ran."""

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
_FAIL_PROMPT = "run a failing command"
_DENY_CMD = "echo nope > denied.txt"
_DENY_ERROR = "Tool execution denied by approval callback"

screen_contains = (f"Denied {_DENY_CMD}", "Ran false")
screen_excludes = (f"Ran {_DENY_CMD}", "Denied false", _DENY_ERROR)

timeline: Timeline = [
    f"{_DENY_PROMPT}\r",
    turn_started(),
    user_msg(_DENY_PROMPT),
    bash_failed(_DENY_CMD, _DENY_ERROR, code="tool_denied"),
    assistant_msg("The command was denied."),
    turn_completed(),
    f"{_FAIL_PROMPT}\r",
    turn_started(),
    user_msg(_FAIL_PROMPT),
    bash_failed("false", "Command exited with status 1"),
    assistant_msg("The command failed."),
    turn_completed(),
]
