"""Dragging the /trusted-folders list's scrollbar scrolls the list."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline
from e2e.app_server.trusted_folders import METHODS, folders

handshake = {
    "workspace/trust/folders/list": folders(
        [f"/srv/repo{index:02d}" for index in range(1, 41)], []
    )
}
request_methods = METHODS

_PRESS = "\x1b[<0;117;17M"
_DRAG = "\x1b[<32;117;37M"
_RELEASE = "\x1b[<0;117;37m"

timeline: Timeline = ["/trusted-folders\r", _PRESS, _DRAG, _RELEASE]
screen_contains = ("/srv/repo40",)
screen_excludes = ("/srv/repo01",)
