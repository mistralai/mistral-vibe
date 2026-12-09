from __future__ import annotations

from e2e.app_server.events import assistant_msg, turn_completed, turn_started, user_msg
from e2e.app_server.scenario import Timeline, take_snapshot

timeline: Timeline = [
    "hi\r",
    turn_started(),
    user_msg("hi"),
    assistant_msg("Hi. What do you need?"),
    turn_completed(),
    "again\r",
    turn_started(),
    user_msg("again"),
    assistant_msg("Here we go again."),
    turn_completed(),
    "/rewind\r",
    "\x1b[D",
    "\x1b[C",
    "\x1b[B",
    # Back to "Edit message from here": on a summarize option, `q` would be typed into its field.
    "\x1b[A",
    "q",
    take_snapshot(),
]

handshake = {"session/rewind/read": {"hasFileChanges": False, "paths": []}}
