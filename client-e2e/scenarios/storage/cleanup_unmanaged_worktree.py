"""An unmanaged worktree shows its tag in the cleanup review, and a broken one stays unticked."""

from __future__ import annotations

import copy

from e2e.app_server.scenario import Timeline
from scenarios.storage._fixtures import REQUEST_METHODS, flagged, usage

_BEFORE = copy.deepcopy(usage(suggested=[]))
_MANUAL_WT = "dashboard-aaaaaaaaaaaa/manual"
_BROKEN_WT = "dashboard-aaaaaaaaaaaa/broken"
_BEFORE["snapshot"]["worktrees"].extend([
    {
        "id": _MANUAL_WT,
        "path": f"/home/user/.vibe/worktrees/{_MANUAL_WT}",
        "branch": "user/manual",
        "repoName": "dashboard",
        "bytes": 2_000_000_000,
        "measuredAt": 1_762_257_540_000,
        "sessionIds": [],
        "leftover": True,
        "managed": False,
        "isCopyOnWrite": False,
    },
    {
        "id": _BROKEN_WT,
        "path": f"/home/user/.vibe/worktrees/{_BROKEN_WT}",
        "branch": "user/broken",
        "repoName": "dashboard",
        "bytes": 40_000_000_000,
        "measuredAt": 1_762_257_540_000,
        "sessionIds": [],
        "leftover": True,
        "managed": False,
        "isCopyOnWrite": False,
    },
])
_BEFORE["snapshot"]["leftoverCleanup"] = {
    "worktreeIds": [_MANUAL_WT],
    "brokenWorktreeIds": [_BROKEN_WT],
    "unknownFolders": [],
    "reclaimableBytes": 2_000_000_000,
}

handshake = flagged({
    "storage/usage/read": _BEFORE,
    "storage/usage/refresh": {"started": False, "reason": "fresh"},
})
request_methods = REQUEST_METHODS

timeline: Timeline = ["/storage", "\r", "\r"]

screen_contains = (
    "[x]    2 GB  dashboard · user/manual",
    "[ ]   40 GB  dashboard · user/broken",
    "not created by Vibe",
    "broken · not saved to git",
    "Clean up 1 item →   frees about 2 GB",
)
