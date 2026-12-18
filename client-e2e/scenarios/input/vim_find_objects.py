"""Vim `f` and `;` find a character on the line, and `ci(` and `ci"` change a block or a string."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, take_snapshot

handshake = {"runtime/read": {"runtime": {"config": {"vimKeybindings": True}}}}

ESC = "\x1b[27u"

timeline: Timeline = [
    'call(a, ")", b) tail',
    ESC,
    # `ci(` from the first comma skips the `)` inside the string.
    "0f,ci(X",
    ESC,
    'osay "hi there" now',
    ESC,
    # `ci"` from before the string changes its text.
    '0ci"yo',
    ESC,
    "oone.two.three",
    ESC,
    # `f.` then `;` reach the second dot, and `D` deletes from it.
    "0f.;D",
    take_snapshot("changed"),
]

screen_contains = ("call(X) tail", 'say "yo" now', "one.two")
screen_excludes = ("INSERT", "VISUAL", "three", "hi there")
