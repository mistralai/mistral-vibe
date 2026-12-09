"""A turn of three bash calls that pack into one tool group."""

from __future__ import annotations

from e2e.app_server.events import (
    assistant_msg,
    bash,
    turn_completed,
    turn_started,
    user_msg,
)
from e2e.app_server.scenario import Timeline


def grouped_turn() -> Timeline:
    """Three calls grouped under `Ran 3 commands`, then Ctrl+O opening every call."""
    return [
        "go\r",
        turn_started(),
        user_msg("go"),
        bash("ls", "alpha\nbeta\ngamma"),
        bash("pwd", "/tmp"),
        bash("whoami", "me"),
        assistant_msg("Done."),
        turn_completed(),
        "\x0f",
    ]
