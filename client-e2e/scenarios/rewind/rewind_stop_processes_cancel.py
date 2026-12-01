"""Escape from the stop-processes step goes back to the session choice without a notice or a new rewind."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline
from scenarios.rewind._stop_processes import HANDSHAKE, REFUSAL, REFUSED

timeline: Timeline = [*REFUSED, "\x1b"]

handshake = HANDSHAKE
request_methods = {"session/rewind"}

screen_contains = ("Keep in current session", "Fork to a new session")
screen_excludes = (REFUSAL, "These background processes")
