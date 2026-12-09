"""Ctrl+C clears text typed during a turn without interrupting, and the hint offers Ctrl+C again."""

from __future__ import annotations

from e2e.app_server.events import turn_started, user_msg
from e2e.app_server.scenario import Timeline

timeline: Timeline = ["first\r", turn_started(), user_msg("first"), "draft", "\x03"]

screen_contains = ("Esc/Ctrl+C to interrupt)",)
screen_excludes = ("draft", "Interrupted")
