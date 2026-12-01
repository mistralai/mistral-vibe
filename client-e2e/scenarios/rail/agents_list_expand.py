"""Ctrl+F grows the subagent list past its ten rows, so a long list shows without scrolling."""

from __future__ import annotations

from e2e.app_server.events import child_session_updated
from e2e.app_server.scenario import Timeline, take_snapshot
from scenarios.rail._fixtures import CTRL_X, DOWN, SETUP, handshake

__all__ = ["handshake"]

_CHILDREN = [
    child_session_updated(
        child_session_id=f"child-{index:02}", name=f"explore-{index:02}"
    )
    for index in range(2, 16)
]

timeline: Timeline = [*SETUP, *_CHILDREN, CTRL_X, DOWN, "\r", "\x06", take_snapshot()]

screen_contains = ("Explore (Explore 15)", "Main conversation", "Ctrl+F collapse")
