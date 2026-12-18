"""Vim Visual modes (`v` and `V`) label the composer border, highlight the selection, and apply operators."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, take_snapshot

handshake = {"runtime/read": {"runtime": {"config": {"vimKeybindings": True}}}}

ESC = "\x1b[27u"

timeline: Timeline = [
    "hello big world",
    ESC,
    # Select "hello" in Visual mode and snapshot the reversed selection + VISUAL label.
    "0ve",
    take_snapshot("visual_char"),
    # Delete "hello", switch to Visual Line, and change the line to "done".
    "dV",
    take_snapshot("visual_line"),
    f"cdone{ESC}",
]

screen_contains = ("done",)
screen_excludes = ("INSERT", "VISUAL", "big world")
