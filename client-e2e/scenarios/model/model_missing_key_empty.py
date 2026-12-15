"""Enter on an empty missing-key prompt sends nothing and keeps the prompt."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline
from scenarios.model._missing_key import CUSTOM, PICK_CUSTOM, handshake

handshake = handshake()
request_methods = {"setup/store-credential"}

timeline: Timeline = [*PICK_CUSTOM, "\r"]
screen_contains = (f"{CUSTOM} requires CUSTOM_API_KEY", "Paste API key")
