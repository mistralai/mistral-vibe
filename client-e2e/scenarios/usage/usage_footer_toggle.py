"""A second click on the usage gauge closes the usage app it opened."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline
from scenarios.usage._shared import CLICK_USAGE, handshake

handshake = handshake()

timeline: Timeline = [CLICK_USAGE, CLICK_USAGE]

screen_contains = ("usage ██▌    42%",)
screen_excludes = ("Agent Statistics",)
