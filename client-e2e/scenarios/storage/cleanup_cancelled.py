"""A running leftover cleanup streams progress, reopens after Esc, and cancels on `c`."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, take_snapshot
from scenarios.storage._fixtures import (
    ESCAPE,
    REQUEST_METHODS,
    SPIKE_WT,
    cleaned,
    flagged,
    updated,
    usage,
)

_BEFORE = usage(suggested=[], leftovers=True)
_REMOVED = [SPIKE_WT]
_PROGRESS = {
    "method": "storage/leftovers/clean/progress",
    "params": {
        "operationId": "$operationId",
        "phase": "checking",
        "itemIndex": 1,
        "itemCount": 4,
        "itemId": SPIKE_WT,
        "entriesChecked": 12_500,
        "removedCount": 0,
        "keptCount": 0,
    },
}

handshake = flagged({
    "storage/usage/read": _BEFORE,
    "storage/usage/refresh": {"started": False, "reason": "fresh"},
    "storage/leftovers/clean": {
        "deferUntil": "storage/leftovers/clean/cancel",
        "removed": _REMOVED,
        "kept": [],
        "cancelled": True,
    },
    "storage/leftovers/clean/cancel": {"cancelled": True},
})
on_request = {
    "storage/leftovers/clean": [_PROGRESS],
    "storage/leftovers/clean/cancel": [updated(cleaned(_BEFORE, _REMOVED))],
}
request_methods = REQUEST_METHODS

timeline: Timeline = [
    "/storage",
    "\r",
    "\r",
    "\r",
    "y",
    take_snapshot("progress"),
    ESCAPE,
    "/storage",
    "\r",
    "c",
    take_snapshot("cancelled"),
]

screen_contains = (
    "Cleanup cancelled. Cleaned up 1 item. Freed about 640 MB.",
    "Clean up 1 leftover worktree and 2 folders",
)
screen_excludes = ("Kept ",)
