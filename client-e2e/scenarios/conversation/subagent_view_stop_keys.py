"""In a child's view `s` stops the highlighted subagent, not the viewed one, and `a` stops every one, as in the subagents window, without typing anything."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline
from scenarios.conversation._subagent_view import (
    ESCAPE,
    OPEN_VIEW,
    STOPPED_ONE,
    STOPPED_TWO,
    handshake,
)

handshake = {
    **handshake,
    # `a` after `s`: explore-2 has already stopped.
    "session/subagents/interrupt": {
        "results": [
            {
                "sessionId": "child-session",
                "name": "explore-1",
                "outcome": "interrupted",
            },
            {"sessionId": "child-2", "name": "explore-2", "outcome": "notRunning"},
        ]
    },
}
on_request = {"turn/interrupt": STOPPED_TWO, "session/subagents/interrupt": STOPPED_ONE}

request_methods = frozenset({
    "session/read",
    "turn/interrupt",
    "session/subagents/interrupt",
})

screen_contains = (
    "⚠ explore-1 stopped: Stopped by user",
    "⚠ explore-2 stopped: Stopped by user",
)
screen_excludes = ("Viewing Explore 1", "[running]")

timeline: Timeline = [
    *OPEN_VIEW,
    "\x1b[B",  # Down — highlight explore-2, explore-1 still in view
    "s",  # stops explore-2, the highlighted one
    "a",  # stops the rest: explore-1
    ESCAPE,  # back to Main
]
