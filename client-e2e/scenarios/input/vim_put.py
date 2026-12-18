"""Vim word objects select (`viw`) and delete (`daw`) a word, and `P` puts it back before the caret."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, take_snapshot

handshake = {"runtime/read": {"runtime": {"config": {"vimKeybindings": True}}}}

ESC = "\x1b[27u"

timeline: Timeline = [
    "hello big world",
    ESC,
    # Select the word "big" with `viw` and snapshot the highlighted selection.
    "0wviw",
    take_snapshot("visual_word"),
    # Leave Visual, delete "big " with `daw`, and put it back at the line start with `P`.
    f"{ESC}daw0P",
]

screen_contains = ("big hello world",)
screen_excludes = ("INSERT", "VISUAL")
