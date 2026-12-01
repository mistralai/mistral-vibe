"""`x` asks before deleting; Enter on the focused Cancel keeps the hook, Delete removes it."""

from __future__ import annotations

from e2e.app_server.hooks import METHODS, PROJECT, USER, hook_file, listing
from e2e.app_server.scenario import Timeline, take_snapshot
from scenarios.hooks_command._data import GUARD, NOTIFY, PLUGIN, listed

handshake = {
    "hooks/list": listed(),
    "hooks/delete": listing(
        hook_file("project", PROJECT, [GUARD]),
        hook_file("user", USER, [NOTIFY]),
        PLUGIN,
    ),
}
request_methods = METHODS | {"telemetry/record"}

_RIGHT = "\x1b[C"
timeline: Timeline = [
    "/hooks\r",
    "x",
    # Cancel is focused first: Enter goes back without deleting.
    "\r",
    "x",
    _RIGHT,
    take_snapshot("confirm"),
    "\r",
]

screen_contains = (
    f"Deleted hook lint in {PROJECT}. It applies to new sessions: run /clear to start one.",
)
screen_excludes = ("Delete hook lint?",)
