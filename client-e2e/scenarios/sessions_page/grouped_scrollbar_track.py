"""Paging a grouped Sessions page list down its scrollbar track skips no session under the pinned header."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, resize
from scenarios.sessions_page._sessions import listed, session

_FOLDERS = ("/workspace", "/projects/website", "/projects/tools")

handshake = listed(
    *(
        session(index, f"Grouped session {index:03d}", _FOLDERS[(index - 1) // 40])
        for index in range(1, 121)
    )
)

_TRACK_CLICK = "\x1b[<0;53;36M\x1b[<0;53;36m"

# Each page shows the session right after the last one the page before showed under the header.
timeline: Timeline = [resize(40, 100), "/resume\r", _TRACK_CLICK, _TRACK_CLICK]
screen_contains = ("Grouped session 061",)
screen_excludes = ("Grouped session 060",)
