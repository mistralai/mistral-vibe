"""Once the turn ends, the held notice leaves and a new pick applies at once."""

from __future__ import annotations

from e2e.app_server.events import assistant_msg, turn_completed, turn_started, user_msg
from e2e.app_server.scenario import Timeline

# The running turn holds the first write; the idle session applies the second.
handshake = {"config/model/write": [{"status": "pending"}, {}]}

# The held answers carry the replay's runtime, mistral-medium-3.5 at medium, which /thinking then follows.
timeline: Timeline = [
    "first\r",
    turn_started(),
    user_msg("first"),
    assistant_msg("Working on it."),
    turn_completed(),
    {"release": 4},
    "/model\r",
    "\x1b[B",
    "\x1b[B",
    "\r",
    "\x1b[B",
    "\r",
    {"release": 1},
    "/thinking\r",
    "\r",
]

screen_contains = ("Applied: thinking medium.",)
screen_excludes = ("Saved; it applies when the current turn ends.", "Failed to apply")
