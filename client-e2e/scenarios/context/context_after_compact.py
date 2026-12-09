"""After a `/compact`, `/context` reads unmeasured like the footer gauge, not 0%."""

from __future__ import annotations

from e2e.app_server.context import handshake as context_handshake, stats_updated
from e2e.app_server.events import (
    SESSION_ID,
    assistant_msg,
    cleared_state,
    turn_completed,
    turn_started,
    user_msg,
)
from e2e.app_server.scenario import Timeline

_state = cleared_state()
_state["session"]["id"] = SESSION_ID
handshake = {
    **context_handshake(usedTokens=0, measured=False, totalCharacters=0, categories=[]),
    "session/compact": {
        "summary": "Compacted summary.",
        "state": _state,
        "sessionLog": {"enabled": False},
    },
}
request_methods = {"session/context/read"}

timeline: Timeline = [
    "hello\r",
    turn_started(),
    user_msg("hello"),
    assistant_msg("Hi there."),
    stats_updated(),
    turn_completed(),
    "/compact\r",
    "/context\r",
]

screen_contains = (
    "200k token window · usage appears after the next response",
    "ctx –/200k",
)
screen_excludes = ("0% (0 of", "usage appears after the first response")
