"""Dragging the /config settings list's scrollbar scrolls the settings."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline
from scenarios.slash_command._config_fixtures import field, fields_read

handshake = {
    "config/fields/read": fields_read(
        *(field(f"setting_{index:02}", "bool", True) for index in range(40))
    )
}

_PRESS = "\x1b[<0;84;6M"
_DRAG = "\x1b[<32;84;37M"
_RELEASE = "\x1b[<0;84;37m"

timeline: Timeline = ["/config\r", _PRESS, _DRAG, _RELEASE]
screen_contains = ("setting_39",)
screen_excludes = ("setting_07",)
