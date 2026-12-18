"""Shared child-view setup: two running subagents, explore-1 opened in its own view."""

from __future__ import annotations

from e2e.app_server.events import (
    agent_result,
    assistant_msg,
    child_entry,
    child_history_state,
    child_session_updated,
    subagent,
    turn_completed,
    turn_started,
    user_msg,
)
from e2e.app_server.scenario import Timeline

PROMPT = "delegate the investigation"
CHILD_RESULT = "Found the grouping code in transcript/grouping.rs."
ESCAPE = "\x1b[27u"
# explore-2 starts after explore-1, so explore-1 is the list's first child row.
_SECOND_CREATED_AT = 1_787_593_261_000

handshake = {
    "session/read#child-session": child_history_state(
        "child-session",
        [child_entry(assistant_msg(CHILD_RESULT)["params"]["entry"], "child-session")],
    ),
    # `a` after `s`: explore-1 has already stopped.
    "session/subagents/interrupt": {
        "results": [
            {
                "sessionId": "child-session",
                "name": "explore-1",
                "outcome": "notRunning",
            },
            {"sessionId": "child-2", "name": "explore-2", "outcome": "interrupted"},
        ]
    },
}

# A stop answers like the server: the child goes idle and the main conversation gets its result.
STOPPED_ONE = [
    child_session_updated("idle"),
    agent_result("cancelled", message="Stopped by user"),
]
STOPPED_TWO = [
    child_session_updated(
        "idle",
        child_session_id="child-2",
        name="explore-2",
        created_at=_SECOND_CREATED_AT,
    ),
    agent_result("cancelled", message="Stopped by user", agent_name="explore-2"),
]
on_request = {"turn/interrupt": STOPPED_ONE, "session/subagents/interrupt": STOPPED_TWO}

OPEN_VIEW: Timeline = [
    f"{PROMPT}\r",
    turn_started(),
    user_msg(PROMPT),
    subagent("find the grouping code"),
    child_session_updated(),
    child_session_updated(
        child_session_id="child-2", name="explore-2", created_at=_SECOND_CREATED_AT
    ),
    turn_completed(),
    {"release_after": 7},
    "\x18",  # Ctrl+X — navigation mode, on the newest conversation item
    "\x1b[B",  # Down — the rail's first chip, its agents item
    "\r",  # Enter — open the subagent list on the Main row
    "\x1b[B",  # Down — highlight explore-1
    "\r",  # Enter — open explore-1's view
]
