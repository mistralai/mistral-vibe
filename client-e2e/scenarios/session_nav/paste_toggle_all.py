"""On a prompt with one of its two pastes shown, navigation mode's Space collapses both."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline
from e2e.pty.mouse import click
from scenarios.input._long_paste import TWO_HANDSHAKE, two_pastes_turn

handshake = TWO_HANDSHAKE
_CTRL_X = "\x18"
_UP = "\x1b[A"

timeline: Timeline = [*two_pastes_turn(), click(45, 8), _CTRL_X, _UP, " "]
screen_contains = ("> compare [Pasted 73 characters] with [Pasted 85 characters]",)
screen_excludes = ("line 5", "row 5")
