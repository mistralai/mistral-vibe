"""Double-clicking a status bar word then Cmd+C copies it with autocopy off."""

from __future__ import annotations

from e2e.app_server.config import ROWS
from e2e.app_server.scenario import Timeline

env = {"SSH_TTY": "/dev/pts/0"}

handshake = {
    "config/read": {"config": {"autocopyToClipboard": False}},
    "runtime/read": {"runtime": {"config": {"autocopyToClipboard": False}}},
}

# The cwd, sessions hint and gauges are buttons, so the word comes from the quit hint a first Ctrl+C shows.
_COLUMN = len("Press Ctrl+C ") + 2
_CLICK = f"\x1b[<0;{_COLUMN};{ROWS}M\x1b[<0;{_COLUMN};{ROWS}m"
_DOUBLE_CLICK = _CLICK * 2
_COMMAND_C = "\x1b[99;9u"

clipboard_contains = ("again",)
clipboard_excludes = ("Ctrl", "quit")

timeline: Timeline = ["\x03", _DOUBLE_CLICK, _COMMAND_C]
