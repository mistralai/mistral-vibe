"""Dragging the Sessions page list's scrollbar scrolls the sessions even when the pointer last rested on the folders."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline
from scenarios.sessions_page._sessions import listed, session

handshake = listed(
    *(session(index, f"Saved session {index:02d}") for index in range(1, 61))
)

_HOVER_FOLDERS = "\x1b[<35;10;7M"
_PRESS = "\x1b[<0;76;10M"
_DRAG = "\x1b[<32;76;37M"
_RELEASE = "\x1b[<0;76;37m"

timeline: Timeline = ["/resume\r", _HOVER_FOLDERS, _PRESS, _DRAG, _RELEASE]
screen_contains = ("Saved session 60",)
screen_excludes = ("Saved session 02 ",)
