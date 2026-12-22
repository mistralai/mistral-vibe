"""Dragging the /skills list's scrollbar scrolls the list."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline
from e2e.app_server.skills import METHODS, catalog, installed, registry_on, skill

handshake = {
    **registry_on(),
    "skills/installed": installed([
        skill(f"skill-{index:02d}") for index in range(1, 41)
    ]),
    "skills/catalog": catalog(),
}
request_methods = METHODS

_PRESS = "\x1b[<0;117;21M"
_DRAG = "\x1b[<32;117;37M"
_RELEASE = "\x1b[<0;117;37m"

timeline: Timeline = ["/skills\r", _PRESS, _DRAG, _RELEASE]
screen_contains = ("skill-40",)
screen_excludes = ("skill-01 ",)
