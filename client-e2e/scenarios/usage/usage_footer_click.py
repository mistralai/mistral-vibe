"""Clicking the footer's usage gauge opens the usage app and re-reads the account."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline
from scenarios.usage._shared import CLICK_USAGE, HOVER_USAGE, handshake

handshake = handshake()
request_methods = {"account/read"}

timeline: Timeline = [HOVER_USAGE, CLICK_USAGE]

screen_contains = ("42% used", "Agent Statistics")
