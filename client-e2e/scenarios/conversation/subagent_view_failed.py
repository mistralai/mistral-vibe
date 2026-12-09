"""A failed subagent shows its error and how to resume it in its own view, not only in the main conversation."""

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
_ERROR = "Error calling the model (ReadError)."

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


screen_contains = (
    "Viewing Explore 1 read-only",
    f"This subagent failed: {_ERROR}",
    "It keeps its work so far. Return to Main conversation and ask the main agent to resume",
    _CHILD_RESULT,
)
screen_excludes = ("Waiting for input", "ready for a new instruction")

timeline: Timeline = [
    f"{_PROMPT}\r",
    turn_started(),
    user_msg(_PROMPT),
    subagent(_TASK),
    child_session_updated(status="blocked"),
    turn_completed(),
    child_session_updated(status="failed", message=_ERROR),
    {"release": 5},  # the running turn plus the blocked child; the rest held
    "\x18",  # Ctrl+X — navigation mode, on the newest conversation item
    "\x1b[B",  # Down — the rail's first chip, its agents item
    "\r",  # Enter — open the subagent list on the Main row
    "\x1b[B",  # Down — highlight the blocked child row
    "\r",  # Enter — open the view: Waiting for input, then the child history
    {"release": 2},  # turn completes; the child fails: its error row
]
