"""Clicks on the conversation, the input box's title row and its hint row keep navigation mode; a click on the prompt's text hands the keyboard back."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, take_snapshot
from scenarios.turn_details._turns import HANDSHAKE, worked_turn

handshake = HANDSHAKE
_CTRL_X = "\x18"


def _click(column: int, row: int) -> str:
    return f"\x1b[<0;{column};{row}M\x1b[<0;{column};{row}m"


timeline: Timeline = [
    *worked_turn(),
    _CTRL_X,
    _click(5, 13),  # the answer
    _click(5, 35),  # the input box's title row, off the model and the mode
    _click(5, 39),  # its hint row
    take_snapshot("kept"),
    _click(5, 36),  # the prompt's text
]
screen_excludes = ("Esc leave",)
