"""A side question the model cannot answer says so in its thread, with the provider's reason."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline

handshake = {
    "session/sideQuestion": {
        "error": {
            "code": "internal_error",
            "message": "The provider is rate limiting requests. Try again in a moment.",
        }
    }
}
request_methods = {"session/sideQuestion"}

timeline: Timeline = ["/btw what is it doing?\r"]

screen_contains = ("Could not answer:", "rate limiting requests", "Esc back")
