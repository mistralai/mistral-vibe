"""Killing the viewed subagent keeps the view and its read-only notice."""

from __future__ import annotations

from e2e.app_server.events import (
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

_PROMPT = "delegate the investigation"
_TASK = "find the grouping code"
_CHILD_RESULT = "Found the grouping code in transcript/grouping.rs."
_CHILD_SESSION_ID = "child-session"

handshake = {
    f"session/read#{_CHILD_SESSION_ID}": child_history_state(
        _CHILD_SESSION_ID,
        [
            child_entry(
                {
                    "id": "child-turn-start",
                    "type": "message",
                    "role": "user",
                    "source": "turn_start",
                    "content": [{"type": "text", "text": _TASK}],
                    "generationStatus": "completed",
                    "createdAt": 1_787_593_260_000,
                    "updatedAt": 1_787_593_260_000,
                },
                _CHILD_SESSION_ID,
            ),
            child_entry(
                assistant_msg(_CHILD_RESULT)["params"]["entry"], _CHILD_SESSION_ID
            ),
        ],
    )
}

request_methods = frozenset({"session/read"})


screen_contains = ("Viewing Explore 1 read-only", "[stopped]", _CHILD_RESULT)

timeline: Timeline = [
    f"{_PROMPT}\r",
    turn_started(),
    user_msg(_PROMPT),
    subagent(_TASK),
    child_session_updated(status="idle"),
    turn_completed(),
    child_session_updated(status="archived"),  # the kill, held until the view is open
    {"release": 5},  # the running turn plus the idle child; the kill is held
    "\x18",  # Ctrl+X — navigation mode, on the newest conversation item
    "\x1b[B",  # Down — the rail's first chip, its agents item
    "\r",  # Enter — open the subagent list on the Main row
    "\x1b[B",  # Down — highlight the idle child row
    "\r",  # Enter — open the view
    {"release": 2},  # the turn completes, then the kill lands while viewing
]
