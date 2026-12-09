"""With text typed during a turn, Ctrl+C clears it, so the loading line offers only Esc to interrupt."""

from __future__ import annotations

from e2e.app_server.events import turn_started, user_msg
from e2e.app_server.scenario import Timeline

timeline: Timeline = ["first\r", turn_started(), user_msg("first"), "draft"]

screen_contains = ("Esc to interrupt)", "draft")
screen_excludes = ("Esc/Ctrl+C",)
