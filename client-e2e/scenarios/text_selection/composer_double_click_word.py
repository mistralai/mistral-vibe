"""A double-click in the composer selects the word under the pointer and copies it."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, take_snapshot

env = {"SSH_TTY": "/dev/pts/0"}

expected_clipboard = "draft"

timeline: Timeline = [
    "a draft in the composer",
    "\x1b[<0;10;38M\x1b[<0;10;38m\x1b[<0;10;38M\x1b[<0;10;38m",
    take_snapshot(),
]
