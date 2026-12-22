"""While the rename modal is open, a press on the list's scrollbar behind it never scrolls the list."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline
from scenarios.sessions_page._sessions import listed, session

handshake = listed(
    *(session(index, f"Saved session {index:02d}") for index in range(1, 61))
)

_PRESS_IN_TITLE = "\x1b[<0;76;20M"
_DRAG = "\x1b[<32;76;37M"
_RELEASE = "\x1b[<0;76;37m"

timeline: Timeline = ["/resume\r", "r", _PRESS_IN_TITLE, _DRAG, _RELEASE]
screen_contains = ("Rename session", "› ○ Saved session 01")
screen_excludes = ("Saved session 60",)
