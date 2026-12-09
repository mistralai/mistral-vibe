"""Dragging over a sent paste shown in full copies the text, and the click that clears the selection leaves it open."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline
from e2e.pty.mouse import click, drag
from scenarios.input._long_paste import HANDSHAKE, sent_turn

handshake = HANDSHAKE

# One-based cells: the placeholder after `> summarize ` on row 8, then `row 2` on row 10 once the paste shows.
_PLACEHOLDER = (20, 8)
_ROW_2 = ((3, 10), (7, 10))
_ROW_4 = (5, 12)

clipboard_contains = ("row 2",)
screen_contains = ("> summarize row 0", "  row 11")
screen_excludes = ("[Pasted 74 characters]",)

timeline: Timeline = [*sent_turn(), click(*_PLACEHOLDER), drag(*_ROW_2), click(*_ROW_4)]
