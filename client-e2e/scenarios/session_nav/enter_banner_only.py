"""With only the banner on screen, Ctrl+X scrolls the first prompt in on the event loop's next frame, with no other key."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, resize
from scenarios.scroll._page_keys import HOME, TURNS

_CTRL_X = "\x18"

timeline: Timeline = [*TURNS, resize(9, 120), HOME, _CTRL_X]

screen_contains = ("> hi", "r rewind")
