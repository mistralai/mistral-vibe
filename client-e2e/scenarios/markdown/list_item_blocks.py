"""A list item's later paragraphs stay in source order, on their own rows under the item text (VIBE-6500)."""

from __future__ import annotations

from e2e.app_server.events import assistant_msg, turn_completed, turn_started, user_msg
from e2e.app_server.scenario import Timeline

_PROMPT = "explain the steps"
_ANSWER = "\n".join([
    "1. Build the binary.",
    "",
    "   ```",
    "   make build",
    "   ```",
    "",
    "   It lands in the target directory.",
    "",
    "   Run it once to warm the cache.",
    "2. Run the tests.",
])

timeline: Timeline = [
    f"{_PROMPT}\r",
    turn_started(),
    user_msg(_PROMPT),
    assistant_msg(_ANSWER),
    turn_completed(),
]
screen_contains = ("│ make build",)
screen_rows = {
    10: "   1. Build the binary.",
    14: "      It lands in the target directory.",
    15: "      Run it once to warm the cache.",
    16: "   2. Run the tests.",
}
