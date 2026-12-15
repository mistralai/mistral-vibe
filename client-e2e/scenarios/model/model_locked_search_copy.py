"""After Enter opens the plans from a search, `c` copies the link instead of typing into the search."""

from __future__ import annotations

from e2e.app_server.scenario import Action, Timeline
from scenarios.model._locked import PLANS_URL, handshake

handshake = handshake(offer="upgrade_to_pro")

timeline: Timeline = ["/model", "\r", "/", "large", "\r", "c"]

expected_clipboard = PLANS_URL
expected_actions = [Action("open_url", PLANS_URL)]
screen_contains = ("Opening the Vibe Pro plans in your browser.",)
screen_excludes = ("largec",)
