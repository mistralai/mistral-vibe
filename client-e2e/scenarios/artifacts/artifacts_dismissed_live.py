from __future__ import annotations

from e2e.app_server.events import (
    artifact,
    artifact_dismissed,
    assistant_msg,
    turn_completed,
    turn_started,
    user_msg,
)
from e2e.app_server.scenario import Timeline, take_snapshot
from scenarios.artifacts._rail import OPEN_PRS


def _pr(number: int, hour: int) -> dict[str, object]:
    return artifact(
        f"artifact-pr-{number}",
        number=number,
        url=f"https://github.com/mistral-ai/vibe/pull/{number}",
        discovered_at=f"2026-08-27T{hour:02d}:00:00Z",
        display_title=f"Change {number}",
    )


handshake = {
    "artifacts/list": {"artifacts": [_pr(123, 9), _pr(124, 10)]},
    "artifacts/sync": {},
    "artifacts/markViewed": {},
}
request_methods = {"artifacts/list", "artifacts/sync", "artifacts/markViewed"}

screen_excludes = ("Change 124",)

timeline: Timeline = [
    "stop following PR 124\r",
    turn_started(),
    user_msg("stop following PR 124"),
    assistant_msg("Removed it from this session."),
    turn_completed(),
    artifact_dismissed(_pr(124, 10)),
    {"release_after": 6},
    *OPEN_PRS,
    take_snapshot("one PR left"),
]
