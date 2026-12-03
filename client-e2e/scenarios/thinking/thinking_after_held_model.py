"""After a model and level pick a running turn holds, /thinking follows the runtime the held answer carries."""

from __future__ import annotations

from e2e.app_server.events import assistant_msg, turn_started, user_msg
from e2e.app_server.scenario import Timeline

_DEVSTRAL = {
    "name": "devstral-small-latest",
    "alias": "devstral-small",
    "thinking": "low",
    "thinkingLevels": ["off", "low"],
    "supportsImages": False,
    "displayName": "devstral-small",
}

# The held answer carries the runtime the next turn runs.
handshake = {
    "config/model/write": {
        "status": "pending",
        "runtime": {"config": {"activeModel": _DEVSTRAL, "activeModelPinned": True}},
    }
}

# devstral-small offers off and low; the running mistral-medium-3.5 offers off, medium and high.
timeline: Timeline = [
    "first\r",
    turn_started(),
    user_msg("first"),
    assistant_msg("Working on it."),
    {"release": 4},
    "/model\r",
    "\x1b[B",
    "\x1b[B",
    "\r",
    "\x1b[B",
    "\r",
    # Enter keeps the highlighted level, which is the held pick's low.
    "/thinking\r",
    "\r",
]

# The held answer moves the pickers only; the border follows at the next runtime update.
screen_contains = (
    "Saved; it applies when the current turn ends.",
    "mistral-medium-3.5[medium]",
)
screen_excludes = ("Failed to apply", "Applied:")
