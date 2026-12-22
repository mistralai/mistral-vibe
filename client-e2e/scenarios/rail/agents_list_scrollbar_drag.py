"""Dragging the subagent list's scrollbar scrolls the list of conversations."""

from __future__ import annotations

from e2e.app_server.events import child_session_updated
from e2e.app_server.scenario import Timeline
from scenarios.rail._fixtures import CTRL_X, DOWN, SETUP, handshake

__all__ = ["handshake"]

_CHILDREN = [
    child_session_updated(
        child_session_id=f"child-{index:02}", name=f"explore-{index:02}"
    )
    for index in range(2, 26)
]

_PRESS = "\x1b[<0;119;32M"
_DRAG = "\x1b[<32;119;40M"
_RELEASE = "\x1b[<0;119;40m"

timeline: Timeline = [*SETUP, *_CHILDREN, CTRL_X, DOWN, "\r", _PRESS, _DRAG, _RELEASE]
screen_contains = ("Explore (Explore 25)",)
screen_excludes = ("Main conversation",)
