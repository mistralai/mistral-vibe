"""After a manual `/compact`, the next turn's context reading replaces the unmeasured gauge."""

from __future__ import annotations

from e2e.app_server.events import (
    SESSION_ID,
    assistant_msg,
    cleared_state,
    turn_completed,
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


_state = cleared_state()
_state["session"]["id"] = SESSION_ID
handshake = {
    "session/compact": {
        "summary": "Compacted summary.",
        "state": _state,
        "sessionLog": {"enabled": False},
    }
}

timeline: Timeline = [
    "hello\r",
    turn_started(),
    user_msg("hello"),
    assistant_msg("Hi there."),
    _stats(12_500),
    turn_completed(),
    "/compact\r",
    "again\r",
    turn_started(),
    user_msg("again"),
    _stats(3_000),
    turn_completed(),
]

screen_contains = ("3k/200k",)
screen_excludes = ("ctx –", "12.5k/200k")
