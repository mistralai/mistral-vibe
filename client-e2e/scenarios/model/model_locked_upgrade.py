"""On a Free account, `/model` lists the locked models under "Upgrade to use": `s` does nothing, `c` copies the plans link and Enter opens it, without picking the model."""

from __future__ import annotations

from e2e.app_server.scenario import Action, Timeline, take_snapshot
from scenarios.model._locked import ON_LARGE, PLANS_URL, handshake

handshake = handshake(offer="upgrade_to_pro")
request_methods = {"telemetry/record", "config/model/write"}

# `s` does nothing on a locked row, so the picker stays open for `c` and Enter.
timeline: Timeline = [*ON_LARGE, take_snapshot(), "s", "c", "\r"]

expected_clipboard = PLANS_URL
expected_actions = [Action("open_url", PLANS_URL)]
screen_contains = (
    "Opening the Vibe Pro plans in your browser. If your browser did not open, press c to copy the link.",
)
