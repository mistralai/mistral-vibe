"""`/model` and `/config` leave out a model that requires an upgrade."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, take_snapshot
from scenarios.model._locked import handshake

handshake = handshake()

# Open /model, close it, then open the /config active_model choices.
timeline: Timeline = [
    "/model",
    "\r",
    take_snapshot(),
    "\x1b",
    "/config\r",
    "\r",
    take_snapshot(),
]
