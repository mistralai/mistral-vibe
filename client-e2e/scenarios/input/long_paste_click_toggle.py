"""A click on a sent paste's placeholder shows it in full, a click anywhere in its block collapses it back; hovering tints it."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, take_snapshot
from e2e.pty.mouse import click, hover
from scenarios.input._long_paste import HANDSHAKE, sent_turn

handshake = HANDSHAKE

# One-based cells: the placeholder after `> summarize ` on row 8, then the blank right of `row 5` once the paste shows in full.
_PLACEHOLDER = (20, 8)
_BESIDE_ROW_5 = (60, 13)
_PROMPT_TEXT = (5, 8)


screen_contains = ("> summarize [Pasted 74 characters]",)
screen_excludes = ("row 5",)

timeline: Timeline = [
    *sent_turn(),
    hover(*_PLACEHOLDER),
    take_snapshot("placeholder_hover"),
    click(*_PLACEHOLDER),
    hover(*_BESIDE_ROW_5),
    take_snapshot("full_text_hover"),
    click(*_BESIDE_ROW_5),
    # A click on the prompt's own text leaves the paste collapsed.
    click(*_PROMPT_TEXT),
]
