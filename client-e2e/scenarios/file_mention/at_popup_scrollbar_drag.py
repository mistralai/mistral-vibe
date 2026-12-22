"""Dragging the @-mention completion popup's scrollbar scrolls the file list."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline

_PRESS = "\x1b[<0;118;26M"
_DRAG = "\x1b[<32;118;37M"
_RELEASE = "\x1b[<0;118;37m"

timeline: Timeline = ["@at_popup_scroll/", _PRESS, _DRAG, _RELEASE]
screen_contains = ("at_popup_scroll/m.md",)
screen_excludes = ("at_popup_scroll/b.md",)
