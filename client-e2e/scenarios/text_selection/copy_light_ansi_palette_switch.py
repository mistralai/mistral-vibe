"""A copied reply shines in the terminal's bright blue, then its cyan after an in-session switch to ansi-light."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, advance, take_snapshot
from scenarios.text_selection._copy_light import COPIED, REPLY, SELECT

env = {"VIBE_THEME": "ansi-dark", "SSH_TTY": "/dev/pts/0"}
handshake = {
    "config/read": {"config": {"theme": "ansi-dark"}},
    "runtime/read": {"runtime": {"config": {"theme": "ansi-dark"}}},
    "config/write": {"runtime": {"config": {"theme": "ansi-light"}}},
}
terminal_responses = {
    f"\x1b]4;{index};?\x1b\\": f"\x1b]4;{index};rgb:{rgb}\x1b\\"
    for index, rgb in {
        0: "10/18/20",
        4: "50/60/b0",
        6: "38/a8/94",
        12: "84/90/d8",
    }.items()
}

# The theme picker lists ansi-light seven rows above ansi-dark.
_ANSI_LIGHT = "k" * 7 + "\r"
timeline: Timeline = [
    *REPLY,
    SELECT,
    advance(200),
    take_snapshot("ansi-dark"),
    "/theme\r",
    _ANSI_LIGHT,
    SELECT,
    advance(200),
    take_snapshot("ansi-light"),
]
clipboard_contains = (COPIED,)
