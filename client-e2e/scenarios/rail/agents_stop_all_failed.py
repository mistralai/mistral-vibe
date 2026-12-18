"""When stopping every subagent fails for one of them, the conversation names it and why; the others still stop."""

from __future__ import annotations

from e2e.app_server.events import child_session_updated
from e2e.app_server.scenario import Timeline
from scenarios.rail._fixtures import CTRL_X, SETUP, handshake as rail_handshake

handshake = {
    **rail_handshake,
    "session/subagents/interrupt": {
        "results": [
            {
                "sessionId": "child-session",
                "name": "explore-1",
                "outcome": "interrupted",
            },
            {
                "sessionId": "child-2",
                "name": "explore-2",
                "outcome": "failed",
                "error": "the runtime did not answer",
            },
        ]
    },
}

timeline: Timeline = [
    *SETUP,
    child_session_updated(child_session_id="child-2", name="explore-2"),
    CTRL_X,
    "s",  # opens the subagents window
    "a",
]

request_methods = ("session/subagents/interrupt",)

screen_contains = ("Failed to stop explore-2: the runtime did not answer",)
screen_excludes = ("explore-1: ",)
