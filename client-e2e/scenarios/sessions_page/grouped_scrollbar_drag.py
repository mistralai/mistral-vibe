"""Dragging a grouped Sessions page list's scrollbar to the bottom shows its last session under the pinned header."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, resize
from scenarios.sessions_page._sessions import listed, session

_FOLDERS = ("/workspace", "/projects/website", "/projects/tools")

handshake = listed(
    *(
        session(index, f"Grouped session {index:02d}", _FOLDERS[(index - 1) // 20])
        for index in range(1, 61)
    )
)

_PRESS = "\x1b[<0;53;10M"
_DRAG = "\x1b[<32;53;40M"
_RELEASE = "\x1b[<0;53;40m"

timeline: Timeline = [resize(40, 100), "/resume\r", _PRESS, _DRAG, _RELEASE]
screen_contains = ("Grouped session 60",)
screen_excludes = ("Grouped session 30 ",)
