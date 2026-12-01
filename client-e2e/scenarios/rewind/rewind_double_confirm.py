"""A second confirm typed before the rewind answers sends no second rewind."""

from __future__ import annotations

import json

from e2e.app_server.config import FIXTURE_PATH
from e2e.app_server.events import assistant_msg, turn_completed, turn_started, user_msg
from e2e.app_server.scenario import Timeline

_state = json.loads(FIXTURE_PATH.read_text())["handshake"]["session/start"]["state"]

# Digits are not commit keys, so both `1`s (Keep in current session) reach the panel in one read.
timeline: Timeline = [
    "hi\r",
    turn_started(),
    user_msg("hi", entry_id="user-hi"),
    assistant_msg("Hi. What do you need?"),
    turn_completed(),
    "/rewind\r",
    "\r",
    "11",
]

handshake = {
    "session/rewind/read": {"hasFileChanges": False, "paths": []},
    "session/rewind": {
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
    },
}
request_methods = {"session/rewind"}

screen_excludes = ("Rewind to:",)
