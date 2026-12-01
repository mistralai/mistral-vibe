"""Without mouse capture the empty input box names Ctrl+X, the way to reach the clickable parts by keyboard."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline

_CONFIG = {"enableMouseCapture": False}

handshake = {
    "config/read": {"config": _CONFIG},
    "runtime/read": {"runtime": {"config": _CONFIG}},
}
mouse_tracking = False
timeline: Timeline = []
screen_contains = ("Ctrl+X navigate",)
