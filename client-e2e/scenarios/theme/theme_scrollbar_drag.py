"""Dragging the /theme picker's scrollbar scrolls the theme list."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline

_PRESS = "\x1b[<0;117;20M"
_DRAG = "\x1b[<32;117;39M"
_RELEASE = "\x1b[<0;117;39m"

timeline: Timeline = ["/theme\r", _PRESS, _DRAG, _RELEASE]
screen_contains = ("tokyo-night",)
screen_excludes = ("ansi-light",)
