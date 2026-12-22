"""Dragging the add view's candidates scrollbar scrolls the candidates."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline
from e2e.app_server.trusted_folders import METHODS, candidate, folders, inspection

_CHILDREN = inspection(
    candidate("/test/workdir"),
    *(candidate(f"/test/workdir/pkg{index:02d}") for index in range(1, 41)),
)

handshake = {
    "workspace/trust/folders/list": folders(["/srv/repo"], []),
    "workspace/trust/folders/inspect": [
        inspection(candidate("/test/workdir")),
        inspection(candidate("/test/workdir")),
        _CHILDREN,
    ],
}
request_methods = METHODS

timeline: Timeline = [
    "/trusted-folders\r",
    "a",
    "\x15",
    "\x1b[200~/test/workdir/\x1b[201~",
    "\x1b[<0;117;17M",
    "\x1b[<32;117;37M",
    "\x1b[<0;117;37m",
]

screen_contains = ("/test/workdir/pkg40",)
screen_excludes = ("/test/workdir/pkg01",)
