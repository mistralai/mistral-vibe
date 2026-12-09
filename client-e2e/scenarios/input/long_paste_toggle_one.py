"""Of two pastes sent in one prompt, a click on the second shows only it in full; hovering lights only it."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, take_snapshot
from e2e.pty.mouse import click, hover
from scenarios.input._long_paste import TWO_HANDSHAKE, two_pastes_turn

handshake = TWO_HANDSHAKE

# One-based cells on row 8: `> compare [Pasted 73 characters] with ` takes 38, then the second placeholder.
_SECOND = (45, 8)


screen_contains = ("> compare [Pasted 73 characters] with line 0", "  line 11")
screen_excludes = ("row 5",)

timeline: Timeline = [
    *two_pastes_turn(),
    hover(*_SECOND),
    take_snapshot("second_hover"),
    click(*_SECOND),
]
