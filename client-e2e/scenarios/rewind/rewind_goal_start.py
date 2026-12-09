"""Rewind lists a paused goal's "Goal set" line; rewinding there drops the goal and reloads its `/goal` command."""

from __future__ import annotations

import json

from e2e.app_server.config import FIXTURE_PATH
from e2e.app_server.events import (
    assistant_msg,
    entry_added,
    goal,
    goal_notice,
    goal_updated,
    in_turn,
    turn_completed,
    turn_interrupted,
    turn_started,
    user_msg,
)
from e2e.app_server.scenario import AppServerEvent, Timeline, take_snapshot

_state = json.loads(FIXTURE_PATH.read_text())["handshake"]["session/start"]["state"]
_TURN = "turn-goal-continuation-1"
_OBJECTIVE = "Make the parity suite pass"


def _continuation() -> list[AppServerEvent]:
    started = in_turn(turn_started(), _TURN)
    started["params"]["turn"]["queueItemId"] = None
    interrupted = in_turn(turn_interrupted(), _TURN)
    interrupted["params"]["turn"]["queueItemId"] = None
    notice = goal_notice("continued", "Working on the goal", continuation=1)
    notice["id"] = "goal-continuation-1"
    notice["turnId"] = _TURN
    notice["detail"]["startsGoal"] = True
    return [
        started,
        entry_added(notice),
        in_turn(assistant_msg("Running the parity suite now."), _TURN),
        interrupted,
        goal_updated(goal("paused", status_reason="interrupted")),
    ]


handshake = {
    "goal/set": {"goal": goal()},
    "session/rewind/read": {"hasFileChanges": False, "paths": []},
    "session/rewind": {
        "message": f"/goal {_OBJECTIVE}",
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
on_request = {
    "goal/set": [
        goal_updated(goal()),
        entry_added(
            goal_notice(
                "set", f"Goal set: {_OBJECTIVE}", objective=_OBJECTIVE, tokens_used=0
            )
        ),
        *_continuation(),
    ]
}

timeline: Timeline = [
    "hi\r",
    turn_started(),
    user_msg("hi"),
    assistant_msg("Hi. What do you need?"),
    turn_completed(),
    f"/goal {_OBJECTIVE}\r",
    "/rewind\r",
    take_snapshot("goal_start_highlighted"),
    "\r",
    "\r",
    take_snapshot("rewound"),
]

request_methods = ("session/rewind/read", "session/rewind")
screen_contains = (f"/ goal {_OBJECTIVE}",)
screen_excludes = ("Working on the goal", "goal paused")
