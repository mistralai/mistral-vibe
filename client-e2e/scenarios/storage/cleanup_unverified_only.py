"""Only a folder too large to check is left: the cleanup entry still shows, without a size, and opens the review with the folder unticked."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, take_snapshot
from scenarios.storage._fixtures import REQUEST_METHODS, flagged, usage

handshake = flagged({
    "storage/usage/read": usage(suggested=[], unverified=True),
    "storage/usage/refresh": {"started": False, "reason": "fresh"},
})
request_methods = REQUEST_METHODS

# The entry opens the review; Enter with nothing ticked asks to select first and sends nothing.
timeline: Timeline = [
    "/storage",
    "\r",
    take_snapshot(),
    "\r",
    take_snapshot(),
    "\r",
    take_snapshot(),
]

screen_contains = (
    "too large to check  /home/user/.vibe/worktrees/vortex-cccccccccccc/node-cache",
    "Select at least one item first.",
)
