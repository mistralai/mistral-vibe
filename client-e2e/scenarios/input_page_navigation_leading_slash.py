"""A literal leading slash stays in the wrapped prompt during page navigation."""

from __future__ import annotations

from e2e.app_server.events import paste
from e2e.app_server.scenario import Timeline, take_snapshot

_PAGE_DOWN = "\x1b[6~"
_BODY = "abcde" * 30

# Type the slash behind a dummy character and delete it: at the very first character it would open command mode.
timeline: Timeline = [
    paste(_BODY) + "\x01x/\x01\x1b[3~",
    f"\x01{_PAGE_DOWN}",
    "X",
    take_snapshot(),
]
