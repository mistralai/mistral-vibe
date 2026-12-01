"""Switching between two children with same-shaped histories shows each child's own answer."""

from __future__ import annotations

import json

from e2e.app_server.config import FIXTURE_PATH
from e2e.app_server.events import (
    assistant_msg,
    child_entry,
    child_history_state,
    child_session,
    user_msg,
)
from e2e.app_server.scenario import Timeline

_SAVED = "00000000-0000-4000-8000-000000000003"
_FIRST_ID, _SECOND_ID = "child-session", "child-session-2"
_FIRST_RESULT, _SECOND_RESULT = "sleeper-1 done", "sleeper-2 done"


def _history(child_id: str, task: str, result: str) -> dict:
    entries = [
        user_msg(task)["params"]["entry"],
        assistant_msg(result)["params"]["entry"],
    ]
    return child_history_state(
        child_id, [child_entry(entry, child_id) for entry in entries]
    )


_resumed = json.loads(FIXTURE_PATH.read_text())["handshake"]["session/resume"]
_resumed["state"]["childSessions"] = [
    child_session("idle", child_session_id=_FIRST_ID, name="explore-1", created_at=1),
    child_session("idle", child_session_id=_SECOND_ID, name="explore-2", created_at=2),
]

client_args = ("--resume", _SAVED)
handshake = {
    "session/resume": _resumed,
    f"session/read#{_FIRST_ID}": _history(_FIRST_ID, "sleep 3", _FIRST_RESULT),
    f"session/read#{_SECOND_ID}": _history(_SECOND_ID, "sleep 4", _SECOND_RESULT),
}
request_methods = frozenset({"session/resume", "session/read"})

timeline: Timeline = [
    "\x18",  # Ctrl+X — navigation mode, on the newest conversation item
    "\x1b[B",  # Down — the rail's first chip, its agents item, seeded by the resume
    "\r",  # Enter — open the subagent list on the Main row
    "\x1b[B",  # Down — highlight the first child row
    "\r",  # Enter — view the first child
    "\x1b[B",  # Down — highlight the second child row
    "\r",  # Enter — view the second child
]

screen_contains = ("Viewing Explore 2 read-only", "sleep 4", _SECOND_RESULT)
screen_excludes = (_FIRST_RESULT,)
