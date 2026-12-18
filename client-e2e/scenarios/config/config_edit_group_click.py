"""While a setting is edited, a click on another sidebar group leaves the editor and opens that group."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline

_CLICK_MODELS = "\x1b[<0;5;6M\x1b[<0;5;6m"

timeline: Timeline = ["/config\r", "\r", _CLICK_MODELS]
screen_contains = ("Which models run, their providers and context limits",)
screen_excludes = ("Save to",)
