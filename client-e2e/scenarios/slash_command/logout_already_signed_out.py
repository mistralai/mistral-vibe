"""`/logout` stays in the TUI with a clean message when already signed out."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline

handshake = {
    "setup/logout": {"signedOut": False, "clearedOidc": False, "clearedApiKey": False}
}
request_methods = {"setup/logout"}
screen_contains = ("You are already signed out.",)

timeline: Timeline = ["/logout\r"]
