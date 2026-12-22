"""Dragging the /hooks list's scrollbar scrolls the list."""

from __future__ import annotations

from e2e.app_server.hooks import METHODS, PROJECT, hook, hook_file, listing
from e2e.app_server.scenario import Timeline

handshake = {
    "hooks/list": listing(
        hook_file(
            "project",
            PROJECT,
            [
                hook(f"hook-{index:02d}", "post_agent", "make lint")
                for index in range(1, 41)
            ],
        )
    )
}
request_methods = METHODS

_PRESS = "\x1b[<0;117;23M"
_DRAG = "\x1b[<32;117;37M"
_RELEASE = "\x1b[<0;117;37m"

timeline: Timeline = ["/hooks\r", _PRESS, _DRAG, _RELEASE]
screen_contains = ("hook-40",)
screen_excludes = ("hook-01 ",)
