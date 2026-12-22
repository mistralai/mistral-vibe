"""Dragging the /hooks details pane's scrollbar scrolls the highlighted hook's details."""

from __future__ import annotations

from e2e.app_server.hooks import METHODS, PROJECT, hook, hook_file, listing
from e2e.app_server.scenario import Timeline

_COMMAND = " ".join(f"./step{index:03d}.sh" for index in range(1, 151))

handshake = {
    "hooks/list": listing(
        hook_file("project", PROJECT, [hook("long", "post_agent", _COMMAND)])
    )
}
request_methods = METHODS

_PRESS = "\x1b[<0;117;24M"
_DRAG = "\x1b[<32;117;37M"
_RELEASE = "\x1b[<0;117;37m"

timeline: Timeline = ["/hooks\r", _PRESS, _DRAG, _RELEASE]
screen_contains = ("./step150.sh",)
screen_excludes = ("./step001.sh",)
