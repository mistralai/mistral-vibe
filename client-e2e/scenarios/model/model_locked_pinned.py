"""A pinned model the plan locks stays listed and marked current, even with no plan offer to unlock it."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline
from scenarios.model._locked import LARGE, handshake

handshake = handshake(pinned=True)

timeline: Timeline = ["/model", "\r"]

screen_contains = ("Upgrade to use", f"› {LARGE}")
screen_excludes = ("Enter upgrade", "copy upgrade link")
