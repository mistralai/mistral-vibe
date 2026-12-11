"""A session without a model pin shows the configured default and its reasoning level."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, advance
from scenarios.sessions_page._sessions import listed, session

_SAVED = "00000000-0000-4000-8000-000000000002"

# The shared fixture configures mistral-medium-3.5 as the host's default model.
handshake = {
    **listed(
        session(1, "Current work"),
        session(2, "Unknown saved model", reasoningEffort="high"),
    ),
    f"session/read#{_SAVED}": {
        "state": {"eventId": 1, "session": {"id": _SAVED}, "history": []}
    },
}
request_methods = {"session/read"}
timeline: Timeline = ["/sessions", "\r", "\x1b[B", advance(200)]
screen_contains = (
    "Unknown saved model",
    "Id         00000002",
    "Model",
    "mistral-medium-3.5 (default)",
    "high",
    "reasoning",
)
