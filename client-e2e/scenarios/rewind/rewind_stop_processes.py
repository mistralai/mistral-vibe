"""A rewind refused for running background processes lists them; confirming re-sends it stopping them."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, take_snapshot
from scenarios.rewind._stop_processes import HANDSHAKE, REFUSAL, REFUSED

timeline: Timeline = [*REFUSED, take_snapshot(), "\r"]

handshake = HANDSHAKE
request_methods = {"session/rewind"}

screen_excludes = (REFUSAL, "These background processes", "Rewind to:")
