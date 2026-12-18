"""A narrow /config shows one pane: Esc backs out to the groups, Enter opens one."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, resize, take_snapshot

timeline: Timeline = [resize(30, 44), "/config\r", "\x1b", take_snapshot(), "jj\r"]

screen_contains = ("Permissions", "Skip all tool approvals", "Esc back")
