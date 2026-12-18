"""The sidebar lists Common first; ←, j and Enter open the next group's settings."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, take_snapshot

timeline: Timeline = ["/config\r", "\x1b[D", "j", "\r", take_snapshot()]

screen_contains = ("Which models run, their providers and context limits", "Enter edit")
