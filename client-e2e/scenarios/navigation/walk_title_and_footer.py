"""Ctrl+X with no rail chip lands on the model; arrows walk the border to the context gauge, whose Enter opens `/context`."""

from __future__ import annotations

from e2e.app_server.context import handshake
from e2e.app_server.scenario import Timeline, take_snapshot

_CTRL_X = "\x18"
_RIGHT = "\x1b[C"
_DOWN = "\x1b[B"

handshake = handshake()
request_methods = {"session/context/read", "telemetry/record"}
timeline: Timeline = [
    _CTRL_X,
    take_snapshot("model"),
    _RIGHT,
    _DOWN,
    take_snapshot("footer"),
    "\r",
]
screen_contains = ("auto-compact at",)
