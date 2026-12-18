"""Vim `d`, `y` and `c` take the characters `h` and `l` move across."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline

handshake = {"runtime/read": {"runtime": {"config": {"vimKeybindings": True}}}}

ESC = "\x1b[27u"

timeline: Timeline = [
    "hello world",
    ESC,
    # `dl` deletes the first character, `dh` the one before the last.
    "0dl$dh",
    # `yl` then `P` doubles the first character, and `cl` changes it.
    "0ylP0clY",
    ESC,
]

screen_contains = ("Yello word",)  # typos:disable-line
screen_excludes = ("INSERT", "hello", "world")
