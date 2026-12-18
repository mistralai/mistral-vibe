"""A running child's view shows `s stop  a stop all  Esc back` in its footer and `Ctrl+C to interrupt` on its status line; Esc offers no interrupt there."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, take_snapshot
from scenarios.conversation._subagent_view import CHILD_RESULT, OPEN_VIEW, handshake

__all__ = ["handshake"]

timeline: Timeline = [*OPEN_VIEW, take_snapshot("running")]

screen_contains = (
    "Viewing Explore 1",
    CHILD_RESULT,
    "s stop  a stop all  Esc back",
    "Running (Ctrl+C to interrupt)",
)
screen_excludes = ("Esc to interrupt", "Esc/Ctrl+C", "read-only")
