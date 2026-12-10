"""Clicking inside a leading `/command` keeps the slash menu open, filtered up to the caret."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline

# The composer's `/ sta` sits on SGR row 38; column 4 puts the caret after `/s`.
_CLICK = "\x1b[<0;4;38M\x1b[<0;4;38m"

timeline: Timeline = ["/sta", _CLICK]

screen_contains = ("/ sta", "/status", "/stress")
