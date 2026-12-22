"""Dragging a skill page's body scrollbar scrolls the body."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline
from e2e.app_server.skills import METHODS, long_body_handshake

handshake = long_body_handshake()
request_methods = METHODS

_PRESS = "\x1b[<0;117;29M"
_DRAG = "\x1b[<32;117;37M"
_RELEASE = "\x1b[<0;117;37m"

timeline: Timeline = ["/skills\r", "\r", _PRESS, _DRAG, _RELEASE]
screen_contains = ("Step 60:",)
screen_excludes = ("Step 1:",)
