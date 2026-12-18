"""In navigation mode the usage gauge carries the letter `u`, which opens the usage app."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, take_snapshot
from scenarios.usage._shared import CTRL_X, handshake

handshake = handshake()
request_methods = {"account/read"}

timeline: Timeline = [CTRL_X, take_snapshot("letters"), "u"]

screen_contains = ("42% used", "Agent Statistics")
