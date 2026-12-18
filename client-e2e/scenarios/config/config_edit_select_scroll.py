"""A selection in a long value's box follows the text a wheel notch scrolls."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, take_snapshot
from scenarios.slash_command._config_fixtures import field, fields_read

_TOOLS = [f"tool_{index:02}" for index in range(30)]
handshake = {"config/fields/read": fields_read(field("disabled_tools", "list", _TOOLS))}

_DRAG = "\x1b[<0;91;11M\x1b[<32;94;13M\x1b[<0;94;13m"
_WHEEL_UP = "\x1b[<64;95;12M"

timeline: Timeline = [
    "/config\r",
    "\r",
    _DRAG,
    take_snapshot(),
    _WHEEL_UP,
    take_snapshot(),
]
screen_contains = ("tool_",)
