"""A folder the server could not check is listed in the cleanup review, tagged and unchecked, out of the suggestion and its estimate until the user checks it."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, take_snapshot
from scenarios.storage._fixtures import (
    BIG_DIR,
    DOWN,
    REQUEST_METHODS,
    RETRY_WT,
    SCRATCH_DIR,
    SPIKE_WT,
    TARGET_DIR,
    cleaned,
    flagged,
    updated,
    usage,
)

_BEFORE = usage(suggested=[], leftovers=True, unverified=True)
_REMOVED = [SPIKE_WT, RETRY_WT, TARGET_DIR, SCRATCH_DIR, BIG_DIR]

handshake = flagged({
    "storage/usage/read": _BEFORE,
    "storage/usage/refresh": {"started": False, "reason": "fresh"},
    "storage/leftovers/clean": {"removed": _REMOVED, "kept": []},
})
on_request = {"storage/leftovers/clean": [updated(cleaned(_BEFORE, _REMOVED))]}
request_methods = REQUEST_METHODS

# The suggestion counts 2 worktrees and 2 folders; the review shows the third folder unchecked, the
# user checks it (the estimate grows), and `y` sends it with the others.
timeline: Timeline = [
    "/storage",
    "\r",
    take_snapshot(),
    "\r",
    take_snapshot(),
    DOWN,
    DOWN,
    DOWN,
    DOWN,
    " ",
    take_snapshot(),
    "\r",
    "y",
    take_snapshot(),
]

screen_contains = ("Cleaned up 5 items. Freed about 7.1 GB.",)
screen_excludes = ("Kept ",)
