"""An open PR with failing CI keeps its green dot on the rail and in its window, and gets a red ✗ in both."""

from __future__ import annotations

from e2e.app_server.events import artifact
from e2e.app_server.scenario import Timeline, take_snapshot
from scenarios.artifacts._rail import OPEN_PRS

_FAILING = artifact(
    "artifact-pr-124",
    number=124,
    url="https://github.com/mistral-ai/vibe/pull/124",
    discovered_at="2026-08-27T10:00:00Z",
    display_title="Queue /compact while a turn runs",
)
_FAILING["details"] |= {
    "state": "open",
    "prStatus": "action_needed",
    "prStatusReason": "checks_failing",
}

handshake = {
    "artifacts/list": {"artifacts": [_FAILING]},
    "artifacts/sync": {},
    "artifacts/markViewed": {},
}
request_methods = {"artifacts/list", "artifacts/sync", "artifacts/markViewed"}
screen_contains = (
    "● PR #124 ✗",
    "● #124  Queue /compact while a turn runs  open · ✗ CI failing",
)

timeline: Timeline = [*OPEN_PRS, take_snapshot()]
