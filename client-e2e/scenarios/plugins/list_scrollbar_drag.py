"""Dragging the /plugins list's scrollbar scrolls the list."""

from __future__ import annotations

from e2e.app_server.plugins import METHODS, catalog, entry
from e2e.app_server.scenario import Timeline

handshake = {
    "plugin_catalog/read": catalog([
        entry(f"plugin-{index:02d}", f"{index:032x}") for index in range(1, 41)
    ])
}
request_methods = METHODS

_PRESS = "\x1b[<0;117;17M"
_DRAG = "\x1b[<32;117;37M"
_RELEASE = "\x1b[<0;117;37m"

timeline: Timeline = ["/plugins\r", _PRESS, _DRAG, _RELEASE]
screen_contains = ("plugin-40",)
screen_excludes = ("plugin-01 ",)
