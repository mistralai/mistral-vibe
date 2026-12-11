"""A chip click counts as a rail use: the `Ctrl+X to navigate` hint goes and the chips stay put."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline
from scenarios.rail._fixtures import SETUP, handshake

__all__ = ["handshake"]

# Rail sits on row 36 above the 1-row composer, then rises to row 34 above the 3-row Todo window.
_OPEN_TODO = "\x1b[<0;116;36M\x1b[<0;116;36m"
_CLOSE_TODO = "\x1b[<0;116;34M\x1b[<0;116;34m"

timeline: Timeline = [*SETUP, _OPEN_TODO, _CLOSE_TODO, "typed"]

screen_contains = ("> typed", "◐ 1 agent · ▪ 2 tasks · ▶ goal 4m · ≡ 1/3")
screen_excludes = ("to navigate", "Todo 1/3")
