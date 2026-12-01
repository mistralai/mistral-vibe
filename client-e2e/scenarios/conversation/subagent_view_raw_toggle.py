"""A child viewed before `/raw` shows its answer's Markdown source when viewed again."""

from __future__ import annotations

import json

from e2e.app_server.config import FIXTURE_PATH
from e2e.app_server.events import (
    assistant_msg,
    child_entry,
    child_history_state,
    child_session,
)
from e2e.app_server.scenario import Timeline

_SAVED = "00000000-0000-4000-8000-000000000003"
_CHILD_ID = "child-session"
_RESULT = "**sleeper-1** done"

_resumed = json.loads(FIXTURE_PATH.read_text())["handshake"]["session/resume"]
_resumed["state"]["childSessions"] = [
    child_session("idle", child_session_id=_CHILD_ID, name="explore-1")
]

client_args = ("--resume", _SAVED)
handshake = {
    "session/resume": _resumed,
    f"session/read#{_CHILD_ID}": child_history_state(
        _CHILD_ID, [child_entry(assistant_msg(_RESULT)["params"]["entry"], _CHILD_ID)]
    ),
}
request_methods = frozenset({"session/resume", "session/read"})

timeline: Timeline = [
    "\x18",  # Ctrl+X — navigation mode, on the newest conversation item
    "\x1b[B",  # Down — the rail's first chip, its agents item, seeded by the resume
    "\r",  # Enter — open the subagent list on the Main row
    "\x1b[B",  # Down — highlight the child row
    "\r",  # Enter — view the child, its answer formatted
    "\x1b",  # Esc — back to the main conversation
    "/raw\r",  # turn raw mode on
    "\x18",  # Ctrl+X — navigation mode, on the newest conversation item
    "\x1b[B",  # Down — the rail's first chip, its agents item
    "\r",  # Enter — open the subagent list on the Main row
    "\x1b[B",  # Down — highlight the child row
    "\r",  # Enter — view the child again
]

screen_contains = ("Viewing Explore 1 read-only", _RESULT)
