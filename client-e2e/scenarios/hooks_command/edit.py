"""Enter edits the highlighted hook with its values filled in; saving sends the original name."""

from __future__ import annotations

from e2e.app_server.hooks import METHODS, PROJECT, USER, hook, hook_file, listing
from e2e.app_server.scenario import Timeline
from scenarios.hooks_command._data import GUARD, NOTIFY, PLUGIN, listed

_EDITED = hook(
    "lint",
    "post_agent",
    "make lint-fix",
    match="main",
    description="Lint after each turn",
)

handshake = {
    "hooks/list": listed(),
    "hooks/save": listing(
        hook_file("project", PROJECT, [_EDITED, GUARD]),
        hook_file("user", USER, [NOTIFY]),
        PLUGIN,
    ),
}
request_methods = METHODS | {"telemetry/record"}

# The form opens on the command, its caret at the end.
timeline: Timeline = ["/hooks\r", "\r", "-fix", "\r"]

screen_contains = (f"Saved hook lint in {PROJECT}.", "make lint-fix")
