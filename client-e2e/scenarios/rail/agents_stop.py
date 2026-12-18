"""In the subagents window `s` stops the highlighted subagent: on Main it does nothing, on a running child it interrupts that child's turn."""

from __future__ import annotations

from e2e.app_server.events import agent_result, child_session_updated
from e2e.app_server.scenario import Timeline, take_snapshot
from scenarios.rail._fixtures import CTRL_X, DOWN, SETUP, handshake

__all__ = ["handshake"]

on_request = {
    "turn/interrupt": [
        child_session_updated("idle", context_tokens=2_500),
        agent_result("cancelled", message="Stopped by user"),
    ]
}

timeline: Timeline = [
    *SETUP,
    CTRL_X,
    "s",  # opens the subagents window
    take_snapshot("window"),
    "s",  # on Main: nothing to stop
    DOWN,
    "s",  # stops explore-1
    take_snapshot("stopped"),
]

screen_contains = (
    "⚠ explore-1 stopped: Stopped by user",
    "Explore (Explore 1) [ready]",
)
screen_excludes = ("stop all",)
