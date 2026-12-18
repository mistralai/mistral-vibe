"""An app server without `session/scratchpad/read` gets an error in the app that says to update Vibe."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline

handshake = {
    "session/scratchpad/read": {
        "error": {
            "code": "method_not_found",
            "message": "Method not found: session/scratchpad/read",
        }
    }
}
request_methods = {"session/scratchpad/read"}

timeline: Timeline = ["/scratchpad\r"]

screen_contains = (
    "Scratchpad",
    "This app server cannot show the scratchpad yet; update Vibe.",
)
