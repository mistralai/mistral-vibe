"""With a pay-per-use API key the usage app explains there is no plan usage, and still shows the statistics."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline

handshake = {
    "account/read": {
        "account": {
            "status": "ready",
            "plan": {"kind": "api", "name": "workspace"},
            "planOffer": None,
            "rateLimitAction": None,
        }
    }
}

timeline: Timeline = ["/usage\r"]

screen_contains = (
    "Your API key is billed per use, so there is no Vibe plan usage to show.",
    "Agent Statistics",
)
screen_excludes = ("% used",)
