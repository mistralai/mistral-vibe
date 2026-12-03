"""A broken managed worktree is offered separately in the cleanup review, unchecked by default and excluded from the suggestion estimate until the user selects it."""

from __future__ import annotations

import copy

from e2e.app_server.scenario import Timeline, take_snapshot
from scenarios.storage._fixtures import (
    DOWN,
    REQUEST_METHODS,
    SPIKE_WT,
    cleaned,
    flagged,
    updated,
    usage,
)

BROKEN_WT = "dashboard-aaaaaaaaaaaa/broken-wt"
_MB = 1_000_000
_GB = 1_000_000_000


def _before() -> dict[str, object]:
    data = usage(suggested=[], leftovers=True)
    snap = data["snapshot"]
    snap["worktrees"] = [
        *[w for w in snap["worktrees"] if w["id"] != "vortex-cccccccccccc/retry"],
        {
            "id": BROKEN_WT,
            "path": f"/home/user/.vibe/worktrees/{BROKEN_WT}",
            "branch": "vibe/broken-wt",
            "repoName": "dashboard",
            "bytes": 2 * _GB,
            "measuredAt": snap["measuredAt"],
            "sessionIds": [],
            "leftover": True,
            "managed": True,
            "isCopyOnWrite": False,
        },
    ]
    snap["leftoverCleanup"] = {
        "worktreeIds": [SPIKE_WT],
        "brokenWorktreeIds": [BROKEN_WT],
        "unknownFolders": [],
        "reclaimableBytes": 640 * _MB,
    }
    return data


_BEFORE = _before()
_REMOVED = [SPIKE_WT, BROKEN_WT]


def _after() -> dict[str, object]:
    after = cleaned(copy.deepcopy(_BEFORE), _REMOVED)
    after["snapshot"]["leftoverCleanup"]["brokenWorktreeIds"] = []
    return after


handshake = flagged({
    "storage/usage/read": _BEFORE,
    "storage/usage/refresh": {"started": False, "reason": "fresh"},
    "storage/leftovers/clean": {"removed": _REMOVED, "kept": []},
})
on_request = {"storage/leftovers/clean": [updated(_after())]}
request_methods = REQUEST_METHODS

timeline: Timeline = [
    "/storage",
    "\r",
    take_snapshot(),
    "\r",
    take_snapshot(),
    DOWN,
    " ",
    take_snapshot(),
    "\r",
    "y",
    take_snapshot(),
]

screen_contains = ("Cleaned up 2 items. Freed about 2.6 GB.",)
screen_excludes = ("Kept ",)
