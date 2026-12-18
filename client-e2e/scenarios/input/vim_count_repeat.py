"""Vim `.` repeats the last change with a new count, `yy` yanks a line, and a counted `p` puts it twice."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, take_snapshot

handshake = {"runtime/read": {"runtime": {"config": {"vimKeybindings": True}}}}

ESC = "\x1b[27u"

timeline: Timeline = [
    "a b c d e f",
    ESC,
    # `dw` deletes "a ", then `3.` deletes the next three words.
    "0dw3.",
    # `yy` yanks the remaining line and `2p` puts it twice below.
    "yy2p",
    take_snapshot("repeated"),
]

screen_contains = ("e f",)
screen_excludes = ("INSERT", "VISUAL", "a b", "c d")
