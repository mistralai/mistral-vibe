"""`/logout` calls `setup/logout` and exits the TUI cleanly when credentials were cleared."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline

handshake = {
    "setup/logout": {"signedOut": True, "clearedOidc": True, "clearedApiKey": False}
}
exit_after_last_step = True
request_methods = {"setup/logout"}

timeline: Timeline = ["/logout\r"]
