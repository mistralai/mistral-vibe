"""The interrupt marker offering /retry shows `Enter retry` among its keys."""

from __future__ import annotations

from e2e.app_server.events import (
    assistant_msg,
    discard_entry,
    turn_interrupted,
    turn_started,
    user_msg,
)
from e2e.app_server.scenario import Timeline

_CTRL_X = "\x18"

on_request = {
    "turn/interrupt": [discard_entry("partial", cause="interrupt"), turn_interrupted()]
}

screen_contains = ("Enter retry",)
screen_excludes = ("r rewind",)

timeline: Timeline = [
    "hello\r",
    turn_started(),
    user_msg("hello"),
    assistant_msg("Let me che", entry_id="partial", generation_status="in_progress"),
    {"release": 4},
    "\x1b",
    _CTRL_X,
]
