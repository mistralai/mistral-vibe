"""OSC 7577 reports startup, turn persistence, `/clear`, and clears on `/exit`."""

from __future__ import annotations

import copy
import json

from e2e.app_server.config import FIXTURE_PATH, WORKSPACE_DIR
from e2e.app_server.events import assistant_msg, turn_completed, turn_started, user_msg
from e2e.app_server.scenario import Timeline
from e2e.pty.capture import ResumeReport

_fixture = json.loads(FIXTURE_PATH.read_text())["handshake"]
_initial_id = _fixture["session/start"]["state"]["session"]["id"]
_cleared_state = copy.deepcopy(_fixture["session/start"]["state"])
_cleared_state["session"]["id"] = "cleared-session-7577"

env = {"OSC7577_TOKEN": "dummy-token-replace-me", "VIBE_INVOCATION_BIN": "vibe"}

handshake = {
    "session/history/clear": {
        "state": _cleared_state,
        "sessionLog": {
            "enabled": True,
            "sessionId": "cleared-session-7577",
            "persisted": False,
            "path": None,
            "title": None,
            "needsInitialAutoTitle": True,
        },
    }
}

exit_after_last_step = True

timeline: Timeline = [
    "hello\r",
    turn_started(),
    user_msg("hello"),
    assistant_msg("Hi."),
    turn_completed(),
    "/clear\r",
    "/exit\r",
]

_cwd = str(WORKSPACE_DIR)
expected_resume_reports = (
    # Before the first turn, the session is ephemeral so no --resume is sent yet.
    ResumeReport(argv=("vibe",), cwd=_cwd, clear=False, mac_valid=True),
    # Once the first turn starts, the session persists and switches to --resume <id>.
    ResumeReport(
        argv=("vibe", "--resume", _initial_id), cwd=_cwd, clear=False, mac_valid=True
    ),
    # /clear switches to a fresh unpersisted session, dropping --resume until a turn runs.
    ResumeReport(argv=("vibe",), cwd=_cwd, clear=False, mac_valid=True),
    # /exit is user-initiated, so the client sends clear=1.
    ResumeReport(argv=None, cwd=None, clear=True, mac_valid=True),
)
