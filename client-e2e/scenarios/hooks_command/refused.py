"""A save the server refuses keeps the form open with the reason; an empty name never reaches it."""

from __future__ import annotations

from e2e.app_server.hooks import METHODS
from e2e.app_server.scenario import Timeline
from scenarios.hooks_command._data import listed

handshake = {
    "hooks/list": listed(),
    "hooks/save": {
        "error": {
            "code": "invalid_params",
            "message": "/srv/repo/.vibe/hooks.toml already declares a hook named 'lint'. Pick another name.",
        }
    },
}
request_methods = METHODS | {"telemetry/record"}

_DOWN = "\x1b[B"
timeline: Timeline = [
    "/hooks\r",
    _DOWN,
    _DOWN,
    "n",
    # Enter with no name: the form says what is missing, nothing is sent.
    "\r",
    "lint",
    "\t\t\t",
    "true",
    "\r",
]

screen_contains = ("New hook", "already declares a hook named 'lint'")
