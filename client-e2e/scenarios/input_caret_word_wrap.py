"""A word that wraps to the next composer row takes the caret with it, with no extra row."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline

timeline: Timeline = ["a" * 113 + " bcde"]

screen_rows = {35: "> " + "a" * 113, 36: "  bcde"}
screen_cursor = (36, 6)
