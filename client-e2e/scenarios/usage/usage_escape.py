"""Esc closes the usage app and gives the prompt back."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline
from scenarios.usage._shared import ESCAPE, handshake

handshake = handshake()

timeline: Timeline = ["/usage\r", ESCAPE]

screen_excludes = ("Agent Statistics",)
