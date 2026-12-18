"""Ctrl+C in a running child's view interrupts that subagent as Main's own turn would; the next Ctrl+C arms the quit."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline
from scenarios.conversation._subagent_view import OPEN_VIEW, handshake, on_request

__all__ = ["handshake", "on_request"]

request_methods = frozenset({"session/read", "turn/interrupt"})

screen_contains = (
    "Viewing Explore 1",
    "Explore (Explore 1) [ready]",
    "Explore (Explore 2) [running]",
    "Press Ctrl+C again to quit",
)
screen_excludes = ("You can't interact with a subagent directly",)

timeline: Timeline = [
    *OPEN_VIEW,
    "\x03",  # Ctrl+C — interrupts explore-1's turn, the viewed one
    "\x03",  # Ctrl+C — nothing left to interrupt there: arms the quit
]
