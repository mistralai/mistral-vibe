"""An automatic compaction that resets the context reading shows the gauge unmeasured, not 0%."""

from __future__ import annotations

from e2e.app_server.events import (
    SESSION_ID,
    compaction_settled,
    compaction_started,
    turn_started,
    user_msg,
)
from e2e.app_server.scenario import Timeline


def _stats(tokens: int) -> dict:
    """A context reading of `tokens` out of a 200k window."""
    return {
        "method": "session/statsUpdated",
        "params": {
            "sessionId": SESSION_ID,
            "emittedAt": 1_787_593_260_000,
            "stats": {"contextTokens": tokens},
            "contextWindow": 200_000,
        },
    }


timeline: Timeline = [
    "hello\r",
    turn_started(),
    user_msg("hello"),
    _stats(12_500),
    compaction_started(),
    compaction_settled(),
    _stats(0),
]

screen_contains = ("ctx –/200k",)
screen_excludes = ("12.5k/200k", "0/200k")
