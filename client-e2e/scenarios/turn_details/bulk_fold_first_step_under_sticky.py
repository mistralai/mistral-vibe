"""Ctrl+O with a turn's first step cut off under the pinned prompt lands the folded `Worked for` header below the prompt."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline
from scenarios.turn_details._turns import HANDSHAKE
from scenarios.turn_details.group_outline_opening_turn import at_top

handshake = HANDSHAKE

_DOWN = "\x1b[<65;10;12M"

# Scrolled so the turn header and its leading tool group header sit above the first row under the pinned `> go`.
timeline: Timeline = [*at_top, *[_DOWN] * 13, "\x0f"]

screen_rows = {2: "⏵ Worked for <1s · 1 message · 5 tool calls"}
