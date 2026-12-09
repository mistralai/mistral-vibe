"""Double-clicking a status bar word then Cmd+C copies it with autocopy off."""

from __future__ import annotations

from e2e.app_server.config import COLUMNS, ROWS
from e2e.app_server.scenario import Timeline

env = {"SSH_TTY": "/dev/pts/0"}

handshake = {
    "config/read": {"config": {"autocopyToClipboard": False}},
    "runtime/read": {"runtime": {"config": {"autocopyToClipboard": False}}},
    "account/read": {
        "account": {
            "status": "ready",
            "plan": {"kind": "chat", "name": "TEAM", "title": "Team"},
            "planOffer": None,
            "rateLimitAction": None,
            "budget": {"usagePercentage": 40.0, "paygEnabled": False},
        }
    },
}

# The cwd is a copy button, so the word comes from the usage gauge, which ends the
# last terminal row as "usage ██▍    40% · ctx        0/600k".
_RIGHT = "usage ██▍    40% · ctx        0/600k"
_COLUMN = COLUMNS - len(_RIGHT) + 3
_CLICK = f"\x1b[<0;{_COLUMN};{ROWS}M\x1b[<0;{_COLUMN};{ROWS}m"
_DOUBLE_CLICK = _CLICK * 2
_COMMAND_C = "\x1b[99;9u"

clipboard_contains = ("usage",)
clipboard_excludes = ("40%", "/test")

timeline: Timeline = [_DOUBLE_CLICK, _COMMAND_C]
