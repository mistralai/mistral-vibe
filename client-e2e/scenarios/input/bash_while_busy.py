"""A shell command submitted during a turn runs at once, beside it, and says its output stays out of context."""

from __future__ import annotations

from e2e.app_server.events import assistant_msg, manual_shell, turn_started, user_msg
from e2e.app_server.scenario import Timeline

handshake = {
    "session/shellCommand": {
        "accepted": True,
        "lastEventId": 0,
        "contextInjected": False,
    }
}
on_request = {
    "session/shellCommand": [manual_shell("echo during turn", entry_id="$operationId")]
}
screen_contains = (
    "Ran echo during turn",
    "Output not added to context — the agent is running.",
)
screen_excludes = ("cannot be queued", "Queued")
timeline: Timeline = [
    "first\r",
    turn_started(),
    user_msg("first"),
    assistant_msg("Working on it."),
    {"release": 4},
    "!echo during turn",
    "\r",
]
