"""`/scratchpad` during a turn opens the app at once, and Enter shows a note, without queueing a prompt."""

from __future__ import annotations

from e2e.app_server.events import assistant_msg, turn_started, user_msg
from e2e.app_server.scenario import Timeline

handshake = {
    "session/scratchpad/read": {
        "files": [{"path": "plan.md", "content": "Ship it", "truncated": False}]
    },
    "workspace/prompt/prepare": {"prompt": {"promptText": None}},
}
request_methods = {"session/scratchpad/read"}

timeline: Timeline = [
    "long task\r",
    turn_started(),
    user_msg("long task"),
    assistant_msg("Working on it.", generation_status="in_progress"),
    {"release": 4},
    "/scratchpad\r",
    "\r",
]

screen_contains = ("Working on it.", "Scratchpad · plan.md", "Ship it", "Esc back")
screen_excludes = ("Queued", "Slash commands cannot be queued")
