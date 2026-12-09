"""A `/compact` typed during a turn is queued, runs once the turn ends, and sends the prompt typed after it."""

from __future__ import annotations

from typing import Any

from e2e.app_server.events import assistant_msg, turn_completed, turn_started, user_msg
from e2e.app_server.scenario import Timeline, take_snapshot

_LIVE = "00000000-0000-4000-8000-000000000001"
_HANDOFF = "00000000-0000-4000-8000-000000000002"
_TS = 1787821245000


def _state() -> dict[str, Any]:
    """The handed-off session the manual compaction answers with."""
    return {
        "format": "vibe.public-session-state/v1",
        "eventId": 5,
        "session": {
            "id": _HANDOFF,
            "rootSessionId": _LIVE,
            "parentSessionId": _LIVE,
            "title": None,
            "preview": "",
            "status": {"type": "idle"},
            "createdAt": 1787821243784,
            "updatedAt": _TS,
            "cwd": "/workspace",
        },
        "history": [],
        "historyBeforeCursor": None,
        "turns": [],
        "activeCallbacks": [],
        "retrying": None,
    }


handshake = {
    "session/compact": {
        "summary": "Compacted summary.",
        "state": _state(),
        "sessionLog": {"enabled": False},
    }
}

timeline: Timeline = [
    "hello\r",
    turn_started(),
    user_msg("hello"),
    assistant_msg("Working on it."),
    turn_completed(),
    {"release": 4},
    "/compact\r",
    "after\r",
    take_snapshot("queued"),
    {"release": 1},
]

screen_contains = ("Compaction completed.", "after")
