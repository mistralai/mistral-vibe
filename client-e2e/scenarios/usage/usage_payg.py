"""With pay-as-you-go, the usage app's gauge passes 100% and says usage past the allowance is billed."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline
from scenarios.usage._shared import handshake

handshake = handshake({
    "usagePercentage": 117.0,
    "resetAt": "2026-12-01T00:00:00Z",
    "paygEnabled": True,
})

timeline: Timeline = ["/usage\r"]

screen_contains = (
    "117% used",
    "Resets on 1 Dec 2026 · Pay-as-you-go on: usage past 100% is billed",
)
