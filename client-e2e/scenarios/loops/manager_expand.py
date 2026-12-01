"""Ctrl+F grows the loop manager past half the terminal, so a long list of loops shows whole."""

from __future__ import annotations

import copy

from e2e.app_server.events import scheduled_loop
from e2e.app_server.scenario import Timeline, take_snapshot
from scenarios.rail._fixtures import CTRL_X, SETUP, handshake as _rail_handshake

handshake = copy.deepcopy(_rail_handshake)
handshake["session/start"]["state"]["session"]["loops"] = [
    scheduled_loop(
        f"loop-{index:02}",
        f"Watch {index:02}\nCheck number {index:02}.",
        in_seconds=60 * (index + 1),
        interval_seconds=3_600,
    )
    for index in range(24)
]

timeline: Timeline = [*SETUP, CTRL_X, "o", "\x06", take_snapshot()]

screen_contains = ("Watch 23", "Ctrl+F collapse  Esc close")
