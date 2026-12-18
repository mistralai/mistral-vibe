"""The subagents window's `a stop all` interrupts every running or waiting subagent at once."""

from __future__ import annotations

from e2e.app_server.events import agent_result, child_session_updated
from e2e.app_server.scenario import Timeline, take_snapshot
from scenarios.rail._fixtures import CTRL_X, SETUP, handshake as rail_handshake

_CHILDREN = (
    ("child-session", "explore-1", 2_500),
    ("child-2", "explore-2", 1_200),
    ("child-3", "explore-3", 0),
)

handshake = {
    **rail_handshake,
    "session/subagents/interrupt": {
        "results": [
            {"sessionId": child_id, "name": name, "outcome": "interrupted"}
            for child_id, name, _ in _CHILDREN
        ]
    },
}

on_request = {
    "session/subagents/interrupt": [
        *(
            child_session_updated(
                "idle", child_session_id=child_id, name=name, context_tokens=tokens
            )
            for child_id, name, tokens in _CHILDREN
        ),
        *(
            agent_result("cancelled", message="Stopped by user", agent_name=name)
            for _, name, _ in _CHILDREN
        ),
    ]
}

timeline: Timeline = [
    *SETUP,
    child_session_updated(
        child_session_id="child-2", name="explore-2", context_tokens=1_200
    ),
    child_session_updated("blocked", child_session_id="child-3", name="explore-3"),
    CTRL_X,
    "s",  # opens the subagents window
    take_snapshot("window"),
    "a",
    take_snapshot("stopped"),
]

request_methods = ("session/subagents/interrupt",)

screen_contains = (
    "⚠ explore-1 stopped: Stopped by user",
    "⚠ explore-2 stopped: Stopped by user",
    "⚠ explore-3 stopped: Stopped by user",
)
screen_excludes = ("[running]", "[blocked]", "stop all")
