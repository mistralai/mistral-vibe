"""A click on the thread's left rail folds it back into its row."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline

_CLICK_RAIL = "\x1b[<0;1;12M\x1b[<0;1;12m"

handshake = {"session/sideQuestion": {"answer": "Yes, the tests cover it."}}
request_methods = {"session/sideQuestion"}

timeline: Timeline = [{"resize": (24, 80)}, "/btw is the parser tested?\r", _CLICK_RAIL]

screen_contains = ("⏵ btw · is the parser tested? · 1 question",)
screen_excludes = ("Yes, the tests cover it.", "Esc back")
