"""Shared timeline and handshake for a rewind refused while background processes run."""

from __future__ import annotations

import json
from typing import Any

from e2e.app_server.config import FIXTURE_PATH
from e2e.app_server.events import assistant_msg, turn_completed, turn_started, user_msg
from e2e.app_server.scenario import Timeline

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

_processes = [
    {"process_id": "process-a", "command": "sleep 30"},
    {"process_id": "process-b", "command": "npm run dev"},
]
_error: dict[str, Any] = {
    "error": {
        "code": "conflict",
        "message": REFUSAL,
        "data": {
            "harnessCode": "background_processes_running",
            "reason": "background_processes_running",
            "details": {
                "reason": "background_processes_running",
                "processes": _processes,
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
    "session/rewind": [_error, _rewound],
}
