"""Eligible CLI API-key user sees the compact 1-option OIDC migration prompt and snoozes via Esc."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, advance, take_snapshot

handshake = {
    "account/read": {
        "account": {
            "status": "ready",
            "plan": {"kind": "chat", "name": "INDIVIDUAL", "title": "Pro"},
            "planOffer": None,
            "rateLimitAction": None,
            "offerOidcMigration": True,
        }
    }
}
request_methods = {"telemetry/record"}

timeline: Timeline = [take_snapshot("prompt"), "\r", "\x1b", advance(400), "\x1b"]

screen_excludes = ("Switch to Mistral account sign-in",)
