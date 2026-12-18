"""Running /workspace under API-key auth prints the OIDC requirement without opening the picker."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline

handshake = {"initialize": {"cliAuthMechanism": "api_key"}}

timeline: Timeline = ["/workspace\r"]

screen_contains = (
    "/org requires signing in with your Mistral account.",
    "vibe --setup",
)
screen_excludes = ("Choose organization & workspace",)
