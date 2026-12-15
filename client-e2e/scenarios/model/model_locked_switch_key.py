"""With Vibe Pro on another API key, a locked model says how to use the plan, and Enter opens nothing."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline
from scenarios.model._locked import ON_LARGE, handshake

handshake = handshake(offer="switch_api_key")

timeline: Timeline = [*ON_LARGE, "\r"]

expected_actions = []
screen_contains = (
    "Upgrade to use",
    "You have Vibe Pro, but this API key does not use it. Run `vibe --setup` to use it.",
)
screen_excludes = ("Enter upgrade", "Opening the Vibe Pro plans")
