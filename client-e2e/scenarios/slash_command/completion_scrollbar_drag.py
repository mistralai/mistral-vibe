"""Dragging the slash-command completion popup's scrollbar scrolls the command list."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline

_PRESS = "\x1b[<0;118;26M"
_DRAG = "\x1b[<32;118;35M"
_RELEASE = "\x1b[<0;118;35m"

timeline: Timeline = ["/", _PRESS, _DRAG, _RELEASE]
screen_contains = ("Display the Mistral signed-in user",)
screen_excludes = ("Show help message",)
