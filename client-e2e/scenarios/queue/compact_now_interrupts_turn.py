"""An empty Enter on a `/compact` heading the queue interrupts the turn, then compacts once it ends."""

from __future__ import annotations

from e2e.app_server.events import (
    assistant_msg,
    model_wait_started,
    turn_interrupted,
    turn_started,
    user_msg,
)
from e2e.app_server.scenario import Timeline, take_snapshot

_LIVE = "00000000-0000-4000-8000-000000000001"

env = {"VIBE_REPLAY_SETTLE_BUSY": "1"}

handshake = {
    "session/start": {"state": {"session": {"harness": "unified"}}},
    "session/compact": {
        "summary": "Compacted summary.",
        "state": {
            "format": "vibe.public-session-state/v1",
            "eventId": 5,
            "session": {
                "id": "00000000-0000-4000-8000-000000000002",
                "rootSessionId": _LIVE,
                "parentSessionId": _LIVE,
                "title": None,
                "preview": "",
                "status": {"type": "idle"},
                "createdAt": 1787821243784,
                "updatedAt": 1787821245000,
                "cwd": "/workspace",
            },
            "history": [],
            "historyBeforeCursor": None,
            "turns": [],
            "activeCallbacks": [],
            "retrying": None,
        },
        "sessionLog": {"enabled": False},
    },
}

on_request = {"turn/interrupt": [turn_interrupted()]}

timeline: Timeline = [
    "start the build\r",
    turn_started(),
    user_msg("start the build"),
    assistant_msg("The build runs in the background."),
    model_wait_started(),
    {"release": 5},
    "/compact\r",
    take_snapshot("queued"),
    "\r",
]

screen_contains = ("Compaction completed.",)
screen_excludes = ("was dropped", "Queued")
