"""Task markers replace bullets, preserve numbers and align wrapped continuations."""

from __future__ import annotations

from e2e.app_server.events import assistant_msg, turn_completed, turn_started, user_msg
from e2e.app_server.scenario import Timeline, resize, take_snapshot

_PROMPT = "show the release tasks"
_ANSWER = "\n".join([
    "- [x] Build the CLI",
    "  - [ ] Verify the installation on a clean machine before publishing",
    "- Ordinary item",
    "",
    "9. [X] Run tests",
    "",
    "10. [ ] Publish the release notes and share the announcement",
    "",
    "    Keep the previous version available.",
])

screen_contains = (
    "\u2611 Build the CLI",
    "    \u2610 Verify the installation",
    "\u2022 Ordinary item",
    "9. \u2611 Run tests",
    "10. \u2610 Publish the release notes",
)

timeline: Timeline = [
    f"{_PROMPT}\r",
    turn_started(),
    user_msg(_PROMPT),
    assistant_msg(_ANSWER),
    turn_completed(),
    resize(40, 46),
    take_snapshot(),
]
