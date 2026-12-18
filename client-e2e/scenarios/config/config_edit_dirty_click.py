"""A click on another group keeps a changed draft open and says how to save or discard it."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline

_CLICK_MODELS = "\x1b[<0;5;6M\x1b[<0;5;6m"

# Auto compact threshold, the second Common setting, edits as a number.
timeline: Timeline = ["/config\r", "j", "\r", "9", _CLICK_MODELS]
screen_contains = ("Unsaved changes", "Save to")
