"""Shared timeline and answers for the rewind panel's summarize scenarios."""

from __future__ import annotations

import json
from typing import Any

from e2e.app_server.config import FIXTURE_PATH
from e2e.app_server.events import assistant_msg, turn_completed, turn_started, user_msg
from e2e.app_server.scenario import Timeline

SUMMARY = "The user asked to go on; the parser fix is done."

_hi = user_msg("hi", entry_id="user-hi")
_answer = assistant_msg("Hi. What do you need?")
_go_on = user_msg("go on", entry_id="user-go-on")
_going_on = assistant_msg("Going on with the parser.")

# Two turns, then the rewind panel on the latest message.
conversation: Timeline = [
    "hi\r",
    turn_started(),
    _hi,
    _answer,
    turn_completed(),
    "go on\r",
    turn_started(),
    _go_on,
    _going_on,
    turn_completed(),
    "/rewind\r",
]

# Option 2, "Summarize from here".
timeline: Timeline = [*conversation, "2"]


def _checkpoint(scope: str, entry_id: str) -> dict[str, Any]:
    checkpoint = dict(_hi["params"]["entry"])
    checkpoint.update(
        id=entry_id,
        type="checkpoint",
        kind="summary",
        message="Conversation summarized",
        details={"entryId": "user-go-on", "summary": SUMMARY, "scope": scope},
    )
    checkpoint.pop("role", None)
    checkpoint.pop("content", None)
    return checkpoint


def summarized_state(scope: str) -> dict[str, Any]:
    """The state after summarizing around `go on`, on the side `scope` names."""
    state = json.loads(FIXTURE_PATH.read_text())["handshake"]["session/start"]["state"]
    if scope == "from_here":
        checkpoint = _checkpoint(scope, "checkpoint-summary-user-go-on")
        kept = [_hi["params"]["entry"], _answer["params"]["entry"], checkpoint]
    else:
        checkpoint = _checkpoint(scope, "checkpoint-summary-up-to-user-go-on")
        kept = [checkpoint, _go_on["params"]["entry"], _going_on["params"]["entry"]]
    state["history"] = kept
    return state


def answer(scope: str) -> dict[str, Any]:
    """The `session/rewind/summarize` answer for `scope`."""
    return {
        "summary": SUMMARY,
        "state": summarized_state(scope),
        "sessionLog": {
            "enabled": False,
            "sessionId": None,
            "persisted": False,
            "path": None,
            "title": None,
            "needsInitialAutoTitle": False,
        },
    }


handshake = {
    "session/rewind/read": {"hasFileChanges": False, "paths": [], "hasEarlier": True},
    "session/rewind/summarize": answer("from_here"),
}
