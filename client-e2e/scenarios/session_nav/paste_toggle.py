"""On a sent prompt holding a collapsed paste, navigation mode's Space shows the paste in full."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline
from scenarios.input._long_paste import HANDSHAKE, sent_turn

handshake = HANDSHAKE
_CTRL_X = "\x18"
_UP = "\x1b[A"

timeline: Timeline = [*sent_turn(), _CTRL_X, _UP, " "]
screen_contains = ("> summarize row 0", "  row 11", "Space/Enter toggle")
screen_excludes = ("[Pasted 74 characters]",)
