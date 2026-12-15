"""Dragging the status bar then Cmd+C copies its path with autocopy off."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline

env = {"SSH_TTY": "/dev/pts/0"}


handshake = {
    "config/read": {"config": {"autocopyToClipboard": False}},
    "runtime/read": {"runtime": {"config": {"autocopyToClipboard": False}}},
}

# The bottom bar is the last terminal row (40); under replay it reads
# "← sessions · /test/workdir", so "/test/workdir" sits at columns 14-26.
_ROW = 40
_PRESS = f"\x1b[<0;14;{_ROW}M"
# A drag stops before the cell under the pointer, so it ends one cell past the text it selects.
_DRAG = f"\x1b[<32;27;{_ROW}M"
_RELEASE = f"\x1b[<0;27;{_ROW}m"
_COMMAND_C = "\x1b[99;9u"

clipboard_contains = ("/test/workdir",)

timeline: Timeline = [_PRESS + _DRAG + _RELEASE, _COMMAND_C]
