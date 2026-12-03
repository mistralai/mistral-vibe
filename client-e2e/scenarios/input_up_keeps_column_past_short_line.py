"""Up across a shorter composer line keeps the column it started from."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline

timeline: Timeline = ["abcdefgh\nab\nabcdefgh", "\x1b[A", "\x1b[A"]

screen_cursor = (35, 10)
