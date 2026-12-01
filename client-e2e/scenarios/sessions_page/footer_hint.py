"""The footer hints `← sessions` beside the cwd on an empty prompt, hides while typing, and returns after Left then Esc."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, take_snapshot

_LEFT = "\x1b[D"
_ESCAPE = "\x1b[27u"
_BACKSPACE = "\x7f"

timeline: Timeline = [
    take_snapshot("empty"),
    "a",
    take_snapshot("typing"),
    _BACKSPACE,
    _LEFT,
    _ESCAPE,
]
request_methods = {"session/list", "projects/list"}
screen_contains = ("← sessions · /test/workdir",)
