"""A turn failing on the active model's missing key keeps its error, then asks for the key."""

from __future__ import annotations

from e2e.app_server.events import turn_failed, turn_started, user_msg
from e2e.app_server.scenario import Timeline, take_snapshot
from scenarios.model._missing_key import CUSTOM, handshake

_ERROR = "Missing CUSTOM_API_KEY environment variable for custom-provider provider"

handshake = handshake(active_custom=True)

timeline: Timeline = [
    "hello\r",
    turn_started(),
    user_msg("hello"),
    turn_failed(code="invalid_api_key", message=_ERROR),
    take_snapshot(),
]
screen_contains = (_ERROR, f"{CUSTOM} requires CUSTOM_API_KEY", "Esc cancel")
