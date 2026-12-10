"""Shared timelines and handshakes for a rewind or a summary refused while background processes run."""

from __future__ import annotations

import json
from typing import Any

from e2e.app_server.config import FIXTURE_PATH
from e2e.app_server.events import assistant_msg, turn_completed, turn_started, user_msg
from e2e.app_server.scenario import Timeline
from scenarios.rewind import _summarize

_state = json.loads(FIXTURE_PATH.read_text())["handshake"]["session/start"]["state"]

REFUSAL = (
    "Cannot rewind yet: the background process `sleep 30` is still running; the background"
    " process `npm run dev` is still running. Try again when it finishes."
)

# Keep in current session is refused, which opens the stop step.
REFUSED: Timeline = [
    "hi\r",
    turn_started(),
    user_msg("hi", entry_id="user-hi"),
    assistant_msg("Hi. What do you need?"),
    turn_completed(),
    "/rewind\r",
    "\r",
    "\r",
]

_sleep = {"process_id": "process-a", "command": "sleep 30"}
_processes = [_sleep, {"process_id": "process-b", "command": "npm run dev"}]


def refusal(message: str, processes: list[dict[str, str]]) -> dict[str, Any]:
    """The error answer of a rewind or a summary refused while `processes` run."""
    return {
        "error": {
            "code": "conflict",
            "message": message,
            "data": {
                "harnessCode": "background_processes_running",
                "reason": "background_processes_running",
                "details": {
                    "reason": "background_processes_running",
                    "processes": processes,
                },
            },
        }
    }


_rewound: dict[str, Any] = {
    "message": "hi",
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
}

# The first rewind is refused, the one that stops the processes succeeds.
HANDSHAKE = {
    "session/rewind/read": {"hasFileChanges": False, "paths": []},
    "session/rewind": [refusal(REFUSAL, _processes), _rewound],
}

SUMMARY_REFUSAL = (
    "Cannot summarize yet: the background process `sleep 30` is still running."
    " Stop it to summarize now, or try again later."
)

# "Summarize from here" (option 2) with typed instructions is refused, which opens the stop step.
SUMMARY_REFUSED: Timeline = [*_summarize.conversation, "\x1b[B", "keep the paths", "\r"]

# The first summary is refused, the one that stops the processes succeeds.
SUMMARY_HANDSHAKE = {
    **_summarize.handshake,
    "session/rewind/summarize": [
        refusal(SUMMARY_REFUSAL, [_sleep]),
        _summarize.answer("from_here"),
    ],
}
