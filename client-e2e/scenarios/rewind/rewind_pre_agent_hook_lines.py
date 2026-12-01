"""A prompt sent again after a rewind shows only its own pre_agent hook lines.

The first run names no turn, as an older session recorded it; the run after the
rewind names a turn of its own.
"""

from __future__ import annotations

import json

from e2e.app_server.config import FIXTURE_PATH
from e2e.app_server.events import (
    assistant_msg,
    hook_completed,
    hook_run_completed,
    hook_run_started,
    in_turn,
    turn_completed,
    turn_started,
    user_msg,
)
from e2e.app_server.scenario import Timeline

_PROMPT = "say one"


def _untracked(event: dict) -> dict:
    """`event` as an older session recorded it: its hook notice names no turn."""
    event["params"]["entry"]["turnId"] = None
    event["params"]["turnId"] = None
    return event


def _run() -> list[dict]:
    return [
        hook_run_started("pre_agent"),
        hook_completed(
            hook_name="qa-gate",
            content="Context added from QA",
            status="ok",
            scope="pre_agent",
        ),
        hook_run_completed("pre_agent"),
    ]


_state = json.loads(FIXTURE_PATH.read_text())["handshake"]["session/start"]["state"]
# The rewound history of an older session keeps the hook run of the turn it cut,
# without its prompt.
_state["history"] = [_untracked(event)["params"]["entry"] for event in _run()]

timeline: Timeline = [
    f"{_PROMPT}\r",
    *(_untracked(event) for event in _run()),
    user_msg(_PROMPT),
    turn_started(),
    assistant_msg("One."),
    turn_completed(),
    "/rewind\r",
    "\r",
    "\r",
    "\r",
    *(in_turn(event, "turn-after-rewind") for event in _run()),
    in_turn(user_msg(_PROMPT), "turn-after-rewind"),
    turn_started(),
    assistant_msg("One again."),
    turn_completed(),
]

handshake = {
    "session/rewind/read": {"hasFileChanges": False, "paths": []},
    "session/rewind": {
        "message": _PROMPT,
        "restoreErrors": [],
        "restoredPaths": [],
        "state": _state,
        "sessionLog": {
            "enabled": False,
            "sessionId": None,
            "persisted": False,
            "path": None,
            "title": None,
            "needsInitialAutoTitle": False,
        },
    },
}

screen_contains = ("  └ ✓ [qa-gate] Context added from QA", "One again.")
screen_excludes = ("┝ ✓ [qa-gate]",)
