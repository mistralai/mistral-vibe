"""A long list value shows a scrollbar on its box, and a drag on it scrolls the box."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, take_snapshot
from scenarios.slash_command._config_fixtures import field, fields_read

_TOOLS = [f"tool_{index:02}" for index in range(30)]
handshake = {"config/fields/read": fields_read(field("disabled_tools", "list", _TOOLS))}

# The thumb sits at the bottom with the caret: drag it to the top.
timeline: Timeline = [
    "/config\r",
    "\r",
    take_snapshot(),
    "\x1b[<0;118;19M",
    "\x1b[<32;118;9M",
    "\x1b[<0;118;9m",
]
screen_contains = ("tool_00",)
screen_excludes = ("tool_29",)
