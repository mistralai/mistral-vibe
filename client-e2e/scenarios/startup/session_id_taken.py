"""`vibe --session-id UUID` naming a saved session shows the server's refusal."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline

client_args = ("--session-id", "0b6c3f9e-2d4a-4e8b-9c1f-5a7d3e2b1c0a")
handshake = {
    "session/start": {
        "error": {
            "code": "conflict",
            "message": "Session already exists: 0b6c3f9e-2d4a-4e8b-9c1f-5a7d3e2b1c0a",
        }
    }
}
timeline: Timeline = []

screen_contains = (
    "Failed to initialize: session/start failed: [conflict] Session already exists: "
    "0b6c3f9e-2d4a-4e8b-9c1f-5a7d3e2b1c0a",
)
