"""A click on a Save to row chooses it like Tab; Enter then saves there."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline

_HOVER = "\x1b[<35;95;16M"
_CLICK = "\x1b[<0;95;16M\x1b[<0;95;16m"

timeline: Timeline = ["/config\r", "\r", _HOVER, _CLICK, "\r"]
